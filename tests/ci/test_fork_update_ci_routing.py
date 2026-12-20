"""Fork-only: lane routing through the fork's own workflows (fork-ci.yml and its copies).

This is the fork's copy of Nous's tests/ci/test_update_ci_routing.py, which is byte-identical
to Nous and replays Nous's workflows. The copy replays the REAL fork classifier
(scripts/ci/fork_classify_changes.py) through the REAL fork workflow files, with the fork's
expectations: the fork does not schedule upstream install, Desktop or OS update surfaces.
Tests that never read a workflow (the classifier's import-graph ownership) are not copied;
Nous's file runs them. Pair recorded in scripts/ci/fork_ci_copies.json.

Nous's description of what the replay pins:

Update-path CI routing: ownership-derived selectors and the full dispatch chain.

Two failure modes this file pins (independent review R15):

* **Selector drift.** A hand list of "update files" misses whatever the update
  modules import next (``_subprocess_compat``, ``desktop_build_lock``,
  ``memory_provider_migration``, the ``scripts/build`` compilers). Here the
  update entry points' real imports are read from the source (Python AST, ESM
  ``import``/``step()`` literals) and every module they reach must start the
  suite that runs it, or be one of the classifier's declared shared hubs.
* **Dead dispatch.** A lane the classifier sets can still never reach its job:
  ``desktop_updater=true`` with ``python=false`` used to skip ``tests-os``
  entirely. Here the REAL classifier's output is replayed through the REAL
  workflow files (composite action -> ``ci.yaml`` detect outputs -> job
  ``if:``/``with:`` -> the called workflow's job ``if:`` -> the rendered step),
  so a gate that does not consume a lane fails here, not on a PR.
"""

from __future__ import annotations

import ast
import importlib.util
import itertools
import json
import os
import re
import subprocess
import sys
from functools import lru_cache, cache
from pathlib import Path
from typing import Any

import pytest

from hermes_agent.compat.paths import current_module, current_path, original_path
from hermes_platform.host.facts import native_arch
from tests.ci import _gha_expr as gha
from tests.ci import workflow_steps

_REPO = Path(__file__).resolve().parents[2]
_CLASSIFIER = _REPO / "scripts" / "ci" / "fork_classify_changes.py"
_spec = importlib.util.spec_from_file_location("classify_changes_routing", _CLASSIFIER)
assert _spec is not None and _spec.loader is not None
cc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cc)


# -- native Windows lane -------------------------------------------------------------------
# tests.yml runs on Ubuntu; tests-os[windows] imports only list_os_marked_tests.py's files and
# keeps ``-m platforms`` tests its host admits. Python 3 there is a venv holding python.exe alone,
# bash is Git Bash: the replay, its dispatch chain and the ineffective-step controls carry this
# marker so a green Windows job has run them on that layout (review F81-R). Not "any": macOS
# bash 3.2 is not a host the replay has been run on.
_NATIVE_WINDOWS_PLATFORMS = pytest.mark.platforms("linux", "windows")
# Not Windows on arm64: Git for Windows ships an x86-64 MSYS bash.exe there, run under emulation,
# and with the os-tests lane's 16 workers it dies with 0xC000026F (STATUS_WX86_INTERNAL_ERROR) or
# 0xC0000005 before running a line, on replays of unchanged workflows: one copy of this file red
# in ~3 when 16 run at once, against 0/64 on x64 Windows under the same load. The emulator's
# crash is not the replay's to assert on; the x64 Windows row runs the same layout natively.
_EMULATED_BASH = pytest.mark.skipif(
    sys.platform == "win32" and native_arch() == "arm64",
    reason="Git Bash is x86-64 under emulation on Windows arm64 and crashes under parallel load")


def _NATIVE_WINDOWS_TOO(test):
    return _NATIVE_WINDOWS_PLATFORMS(_EMULATED_BASH(test))
_lister_spec = importlib.util.spec_from_file_location("list_os_marked", _REPO / "scripts/ci/list_os_marked_tests.py")
assert _lister_spec is not None and _lister_spec.loader is not None
lister = importlib.util.module_from_spec(_lister_spec)
_lister_spec.loader.exec_module(lister)


# -- the real classifier, as CI runs it ---------------------------------------------


def _real_classifier(paths: list[str]) -> dict[str, bool]:
    """``scripts/ci/classify_changes.py`` as a process, stdin -> ``key=value`` lines."""
    env = {k: v for k, v in os.environ.items() if k not in ("GITHUB_OUTPUT", "GITHUB_EVENT_PATH")}
    env["EVENT_NAME"] = "pull_request_replay"  # never `pull_request`: no gh calls from a test
    out = subprocess.run([sys.executable, str(_CLASSIFIER)], input="\n".join(paths) + "\n",
                         capture_output=True, text=True, env=env, check=True, timeout=60).stdout
    pairs = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    return {k: v == "true" for k, v in pairs.items()}


# -- workflow replay ---------------------------------------------------------------------


@cache
def _yaml(rel: str) -> dict:
    yaml = pytest.importorskip("hermes_yaml")
    return yaml.safe_load((_REPO / rel).read_text(encoding="utf-8-sig"))


def _on(workflow: dict) -> dict:
    return workflow.get("on", workflow.get(True)) or {}


_FORK_UNSHIPPED_LANES = frozenset({
    "desktop_updater", "e2e", "e2e_upgrade", "e2e_desktop_update", "e2e_desktop_core",
})


def _fork_leaves_unshipped(lane: str) -> bool:
    """This fork does not schedule upstream install, Desktop, or OS update surfaces."""
    repo = os.environ.get("GITHUB_REPOSITORY", "switchroom/hermes-agent")
    return repo == "switchroom/hermes-agent" and lane in _FORK_UNSHIPPED_LANES


def _detect_outputs(lanes: dict[str, bool], event_name: str = "workflow_dispatch",
                    inputs: dict[str, Any] | None = None) -> dict[str, Any]:
    """The classifier's lines -> the composite action's outputs -> ci.yaml ``detect`` outputs.

    Replays a manual dispatch by default: E2E lanes reach their consumers only on a dispatch or a
    release run (pull requests and main pushes force them off), and the routing tests below check
    that a set lane reaches its suites."""
    raw = {k: gha.to_string(v) for k, v in lanes.items()}
    action = _yaml(".github/actions/fork-detect-changes/action.yml")
    action_out = {k: gha.render(v["value"], {"steps": {"classify": {"outputs": raw}}})
                  for k, v in action["outputs"].items()}
    detect = _yaml(".github/workflows/fork-ci.yml")["jobs"]["detect"]
    gate = next(s for s in detect["steps"] if s.get("id") == "gate-lanes")
    classify = next(s for s in detect["steps"] if s.get("id") == "classify")
    assert classify["uses"] == "./.github/actions/fork-detect-changes"
    steps = {"classify": {"outputs": action_out}}
    ctx = {
        "steps": steps,
        "github": {
            "event_name": event_name,
            "repository": os.environ.get("GITHUB_REPOSITORY", "switchroom/hermes-agent"),
        },
        "inputs": inputs or {},
    }
    steps["gate-lanes"] = {"outputs": workflow_steps.outputs(gate, ctx)}
    select = next(s for s in detect["steps"] if s.get("id") == "select-jobs")
    steps["select-jobs"] = {"outputs": workflow_steps.outputs(select, ctx, _REPO)}
    return {k: gha.render(v, ctx) for k, v in detect["outputs"].items()}


def _inputs_for(called: str, given: dict[str, Any]) -> dict[str, Any]:
    declared = (_on(_yaml(called)).get("workflow_call") or {}).get("inputs") or {}
    unknown = set(given) - set(declared)
    assert not unknown, f"{called} is passed input(s) it never declares: {sorted(unknown)}"
    return {name: given.get(name, spec.get("default")) for name, spec in declared.items()}


def _run_workflow(rel: str, *, inputs: dict[str, Any], detect: dict[str, Any] | None = None,
                  event_name: str = "pull_request") -> dict:
    """Which jobs of ``rel`` run on ``event_name``, recursing into called workflows.

    Returns ``{job: {"inputs": ..., "jobs": <child result>}}`` for every job that runs.
    ``detect`` (ci.yaml only) is the replayed ``detect`` job's outputs. A called
    workflow sees its caller's event, so every nested ``if`` is evaluated under it.
    """
    jobs = _yaml(rel)["jobs"]
    ran: dict[str, dict] = {}
    done: set[str] = set()
    pending = list(jobs)
    while pending:
        progressed = False
        for name in list(pending):
            body = jobs[name]
            needs = body.get("needs") or []
            needs = [needs] if isinstance(needs, str) else list(needs)
            if any(n not in done for n in needs):
                continue
            pending.remove(name)
            done.add(name)
            progressed = True
            if name == "detect" and detect is not None:
                ran[name] = {"outputs": detect}
                continue
            all_ran = all(n in ran for n in needs)
            ctx = {
                "inputs": inputs,
                "github": {
                    "event_name": event_name,
                    "ref_type": "branch",
                    "repository": os.environ.get("GITHUB_REPOSITORY", "switchroom/hermes-agent"),
                },
                "needs": {n: {"outputs": (ran.get(n) or {}).get("outputs", {}),
                              "result": "success" if n in ran else "skipped"} for n in needs},
                "__status__": {"always": True, "success": all_ran, "failure": False, "cancelled": False},
            }
            cond = body.get("if")
            uses_status = isinstance(cond, str) and re.search(r"\b(always|success|failure|cancelled)\(", cond)
            if not uses_status and not all_ran:
                continue  # implicit success(): a skipped dependency skips this job
            if not gha.condition(cond, ctx):
                continue
            entry: dict[str, Any] = {"ctx": ctx, "body": body}
            # A planning job (e2e-upgrade-plan, the Windows install + update plan) feeds its
            # ``shards`` output to a matrix: replay it so the matrix cells are the real ones.
            plan = next((s for s in body.get("steps", []) if s.get("id") == "plan"), None)
            if plan is not None and "shards" in (body.get("outputs") or {}):
                entry["outputs"] = workflow_steps.outputs(plan, ctx, _REPO)
                assert json.loads(entry["outputs"]["shards"]), f"{rel}: {name} selected no shards"
            uses = body.get("uses")
            if isinstance(uses, str) and uses.startswith("./.github/workflows/"):
                called = uses[2:]
                given = {k: gha.render(v, ctx) for k, v in (body.get("with") or {}).items()}
                entry["inputs"] = _inputs_for(called, given)
                entry["jobs"] = _run_workflow(called, inputs=entry["inputs"], event_name=event_name)
            ran[name] = entry
        assert progressed, f"{rel}: unresolvable needs among {pending}"
    return ran


def _ci_run(lanes: dict[str, bool]) -> dict:
    return _run_workflow(".github/workflows/fork-ci.yml", inputs={}, detect=_detect_outputs(lanes))


def _reached(run: dict, *path: str) -> dict | None:
    node: dict | None = {"jobs": run}
    for job in path:
        node = (node or {}).get("jobs", {}).get(job)
        if node is None:
            return None
    return node


def _selected_test_files(node: dict, name: str, *, windows_only: bool = False) -> set[str]:
    body, ctx = node["body"], node["ctx"]
    steps = [s for s in body["steps"] if s.get("name", "").startswith(name)]
    assert len(steps) == 1, f"missing/ambiguous required step: {name}"
    matrix = body.get("strategy", {}).get("matrix", {})
    if isinstance(matrix, str):
        matrix = gha.render(matrix, ctx)
    if not isinstance(matrix, dict):
        matrix = {}
    if "shard" in matrix:
        cells = [{"shard": s} for s in gha.render(matrix["shard"], ctx)]
    elif "include" in matrix:
        cells = matrix["include"]
    elif "slice" in matrix:
        count = matrix["slices"][0] if isinstance(matrix.get("slices"), list) else matrix.get("slices", 1)
        cells = [{"slice": item, "slices": count} for item in matrix["slice"]]
    else:
        cells = [{}]
    if windows_only:
        cells = [cell for cell in cells if cell.get("marker") == "windows"]
    assert cells, f"{name}: empty matrix"
    selected = set()
    for cell in cells:
        runner = gha.render(body["runs-on"], {**ctx, "matrix": cell})
        context = {**ctx, "matrix": cell, "runner": {
            "os": "Windows" if "windows" in runner else "Linux",
            "arch": "ARM64" if "arm" in runner else "X64",
        }}
        workflow_steps.required(body, context)
        selected |= workflow_steps.selected_files(steps[0], context, _REPO)
    return selected


def _windows_desktop_updater_tests_selected(run: dict) -> bool:
    """tests-os os-tests runs, and its Windows step keeps the desktop-update hand-off files."""
    os_tests = _reached(run, "tests-os", "os-tests")
    if os_tests is None:
        return False
    selected = _selected_test_files(os_tests, "Run ${{ matrix.marker }} tests", windows_only=True)
    expected = {p.relative_to(_REPO).as_posix() for p in
                (_REPO / "tests/scripts/desktop_update").glob("test_desktop_update_windows_*.py")}
    assert expected, "no Windows hand-off consumers exist"
    return expected <= selected


# Each real consumer of a lane, as a path of job names from ci.yaml down.
_CONSUMERS: dict[str, tuple[tuple[str, ...], ...]] = {
    "e2e_upgrade": (
        ("tests", "e2e-upgrade-plan"),
        ("tests", "e2e-upgrade"),
        ("tests-os", "install-update-e2e", "install-update"),
    ),
    "e2e": (("tests", "e2e"), ("tests-os", "e2e-windows")),
    "e2e_desktop_update": (("e2e-desktop-update", "update"),),
}


def _consumers_reached(run: dict, lane: str) -> dict[str, bool]:
    if lane == "desktop_updater":
        return {"tests-os/os-tests[windows] keeps test_desktop_update_windows_*":
                _windows_desktop_updater_tests_selected(run)}
    reached = {}
    for path in _CONSUMERS[lane]:
        node = _reached(run, *path)
        if node is None or path[-1] == "e2e-upgrade-plan":
            reached["/".join(path)] = node is not None
            continue
        name = next(name for _, _, job, name in _REQUIRED_STEP_CASES if job == path[-1])
        reached["/".join(path)] = bool(_selected_test_files(node, name))
    return reached


_GATED = ("python", "desktop_updater", "e2e", "e2e_upgrade", "e2e_desktop_update")


@pytest.mark.parametrize("combo", list(itertools.product((False, True), repeat=len(_GATED))),
                         ids=lambda c: "-".join(n for n, on in zip(_GATED, c) if on) or "none")
def test_every_set_lane_reaches_its_consumer_whatever_the_other_lanes_say(combo):
    """The R15 hole was a parent ``if:`` keyed on ``python`` alone: a TypeScript-only
    change to the hand-off's marker reader set ``desktop_updater`` and nothing ran it."""
    lanes = {k: False for k in cc.classify(["README.md"])}
    lanes.update(zip(_GATED, combo))
    run = _ci_run(lanes)
    for lane in ("desktop_updater", "e2e", "e2e_upgrade", "e2e_desktop_update"):
        reached = _consumers_reached(run, lane)
        if _fork_leaves_unshipped(lane):
            assert not any(reached.values()), f"fork scheduled unshipped {lane}: {reached}"
        elif lanes[lane]:
            assert all(reached.values()), f"{lane}=true but not dispatched: {reached}"
        elif lane != "desktop_updater":
            assert not any(reached.values()), f"{lane}=false but ran anyway: {reached}"


# One-file changes from the review's direct classifier run (acceptance/classifier.json),
# and the suites each must dispatch on a pull request.
_R15_CASES = {
    "scripts/build/desktop.mjs": ("e2e_upgrade", "e2e_desktop_update"),
    "scripts/build/web.mjs": ("e2e_upgrade", "e2e_desktop_update"),
    "hermes_cli/_subprocess_compat.py": ("e2e_upgrade", "e2e_desktop_update"),
    "hermes_cli/desktop_build_lock.py": ("e2e_upgrade", "e2e_desktop_update"),
    "hermes_cli/memory_provider_migration.py": ("e2e_upgrade", "e2e_desktop_update"),
    "hermes_cli/source_build.py": ("e2e_upgrade", "e2e_desktop_update"),
    "hermes_cli/source_completion.py": ("e2e_upgrade", "e2e_desktop_update"),
    "apps/desktop/electron/update-marker.ts": ("desktop_updater", "e2e_desktop_update"),
    "apps/desktop/electron/handoff-result.ts": ("desktop_updater", "e2e_desktop_update"),
}


@_NATIVE_WINDOWS_TOO
@pytest.mark.parametrize("path,lanes", list(_R15_CASES.items()))
def test_update_owner_change_dispatches_its_suites_end_to_end(path, lanes):
    assert (_REPO / current_path(path)).is_file(), f"{path} is gone: update this table"
    classified = _real_classifier([current_path(path)])
    run = _ci_run(classified)
    for lane in lanes:
        assert classified[lane], f"{path}: classifier leaves {lane} off"
        reached = _consumers_reached(run, lane)
        if _fork_leaves_unshipped(lane):
            assert not any(reached.values()), f"fork scheduled unshipped {lane}: {reached}"
        else:
            assert all(reached.values()), f"{path}: {lane}=true never reaches {reached}"


# Review R6 m11: update-path files whose suites the classifier left off. Some land in a sibling
# PR of the update stack (update-marker-gate.ts), so the table routes paths, not files on disk.
_R6_CASES = {
    # The Desktop gate's marker reader: the hand-off script's contract (desktop_updater) and the
    # Desktop update E2E that drives the gate.
    "apps/desktop/electron/update-marker-gate.ts": ("desktop_updater", "e2e_desktop_update"),
    # Stops the backend before a remote update: typecheck/vitest and the hand-off script tests.
    "apps/desktop/electron/remote-lifecycle.ts": ("frontend", "desktop_updater"),
    # The Tauri updater's marker claim: cargo, the only CI that builds it (review CI3).
    "apps/bootstrap-installer/src-tauri/src/marker.rs": ("rust",),
    # The launchers reach the launch repair: the Desktop update relaunches through them too.
    "hermes_cli/_launchers.py": ("e2e_upgrade", "e2e_desktop_update"),
}


@pytest.mark.parametrize("path,lanes", list(_R6_CASES.items()))
def test_update_path_change_selects_every_suite_that_exercises_it(path, lanes):
    classified = _real_classifier([path])
    run = _ci_run(classified)
    for lane in lanes:
        assert classified[lane], f"{path}: classifier leaves {lane} off"
        if lane.startswith("e2e"):
            reached = _consumers_reached(run, lane)
            if _fork_leaves_unshipped(lane):
                assert not any(reached.values()), f"fork scheduled unshipped {lane}: {reached}"
            else:
                assert all(reached.values()), f"{path}: {lane}=true never reaches {reached}"
        if lane == "desktop_updater":
                selected = _windows_desktop_updater_tests_selected(run)
                if _fork_leaves_unshipped(lane):
                    assert not selected, f"{path}: fork scheduled desktop_updater tests"
                else:
                    assert selected, f"{path}: desktop_updater never reaches its tests"


# Review CI2/CI3: update-path files the classifier sent to the wrong suites.
_CI3_CASES = {
    # /api/health `commit`: the Desktop compares it before attaching after an update.
    "hermes_cli/web_routers/status.py": ("python", "e2e_desktop_update"),
    # The SSH remote's marker judge/gate: typecheck/vitest and the marker contract's script tests.
    "apps/desktop/electron/remote-update-marker-programs.ts": ("frontend", "desktop_updater"),
    "apps/desktop/electron/remote-update-marker-programs.test.ts": ("frontend", "desktop_updater"),
}


@pytest.mark.parametrize("path,lanes", list(_CI3_CASES.items()))
def test_update_path_change_reaches_the_suites_that_consume_it(path, lanes):
    test_update_path_change_selects_every_suite_that_exercises_it(path, lanes)


_TAURI_UPDATER = tuple(f"apps/bootstrap-installer/src-tauri/src/{name}.rs" for name in ("marker", "update", "paths"))


def test_every_detect_output_a_lane_sets_is_consumed_by_some_job():
    """A lane output nothing reads is a lane that can never run anything.

    The fork's select-jobs step feeds gate outputs into ci_policy.selected_jobs,
    and later jobs read that aggregate. A lane named by on("...") is consumed.
    e2e_desktop_* and os_tests are not separate fork readers: desktop jobs follow
    python_prod/frontend, and tests-os is not a fork surface.
    """
    ci = _yaml(".github/workflows/fork-ci.yml")
    text = json.dumps({k: v for k, v in ci["jobs"].items() if k != "detect"})
    policy = (_REPO / "scripts/ci/ci_policy.py").read_text(encoding="utf-8")
    replaced = {"e2e_desktop_core", "e2e_desktop_update", "os_tests"}
    unread = [
        k for k in ci["jobs"]["detect"]["outputs"]
        if k not in ("event_name", "python_prod", *replaced)
        and f"needs.detect.outputs.{k}" not in text
        and f'on("{k}")' not in policy
    ]
    assert unread == []


# -- shared cross-language fixtures (review D14) --------------------------------------------

# The job (path from ci.yaml down) that runs each lane's consumers of a shared fixture.
_FIXTURE_LANE_JOBS: dict[str, tuple[str, ...]] = {
    "python": ("tests", "test"),  # pytest on Linux (marker.sh corpus included)
    "rust": ("rust-tests", "bootstrap-installer"),  # cargo test of the Tauri crate
    "frontend": ("js-tests", "check"),  # apps/desktop `check` -> vitest --project electron
}
_CORPUS = "tests/fixtures/update_marker_corpus.json"
_TEST_FILE = re.compile(r"(^tests/(?!ci/).*\.py$)|(_tests?\.rs$)|(\.test\.[cm]?[jt]sx?$)")


def _fixture_lanes_reached(fixture: str) -> dict[str, bool]:
    classified = _real_classifier([fixture])
    run = _ci_run(classified)
    reached = {lane: classified[lane] and _reached(run, *job) is not None
               for lane, job in _FIXTURE_LANE_JOBS.items()}
    reached["desktop_updater"] = classified["desktop_updater"] and _windows_desktop_updater_tests_selected(run)
    return reached


def test_marker_corpus_change_runs_every_language_that_reads_it():
    """The corpus is A7 rule 7's single source of truth for four readers. Classified by
    path alone it selected ``python`` only: cargo (marker_tests.rs), vitest
    (update-marker-corpus.test.ts) and the PowerShell corpus test (desktop_updater on
    the Windows lane) never ran on the PR that edited their expected answers."""
    reached = _fixture_lanes_reached(_CORPUS)
    if _fork_leaves_unshipped("desktop_updater"):
        assert reached["python"] and reached["frontend"], reached
        assert not reached["rust"] and not reached["desktop_updater"], reached
    else:
        assert all(reached.values()), f"{_CORPUS}: a corpus consumer's lane never runs: {reached}"


def _tracked_mentions(name: str) -> list[str]:
    try:
        out = subprocess.run(["git", "-C", str(_REPO), "grep", "-l", "-F", name, "--", "."],
                             capture_output=True, text=True, timeout=60, check=False)
    except OSError:
        pytest.skip("git unavailable: cannot list the fixture's consumers")
    if out.returncode not in (0, 1):
        pytest.skip(f"not a git checkout: {out.stderr.strip()[:200]}")
    return out.stdout.split()


# Listed consumers that land in a named sibling PR merged BEFORE this one (the update batch
# lands LOCK, COMMIT, WIN, DESK, SCRIPTS, POST, then this CI PR). Only these may be absent,
# and only while the sibling is unmerged: an entry whose file exists fails the guard, so the
# table empties when the siblings land and a later deletion of a consumer turns it red.
_LANDS_IN_SIBLING_PR: dict[str, str] = {}  # #132345 and #132354 landed


# -- replay guard sensitivity: mutate data, not the replay implementation ------------------

_REQUIRED_STEP_CASES = (
    ("e2e_desktop_update", ".github/workflows/e2e-desktop-update.yml", "update", "Run the update suite under xvfb"),
    ("e2e_upgrade", ".github/workflows/fork-tests.yml", "e2e-upgrade", "Run upgrade e2e tests"),
    ("e2e_upgrade", ".github/workflows/windows-install-update-e2e.yml", "install-update", "Run Windows install + update E2E"),
    ("desktop_updater", ".github/workflows/tests-os.yml", "os-tests", "Run ${{ matrix.marker }} tests"),
    ("e2e", ".github/workflows/fork-tests.yml", "e2e", "Run e2e tests"),
    ("e2e", ".github/workflows/tests-os.yml", "e2e-windows", "Run Windows E2E suite"),
)


def _mutated_yaml(monkeypatch, rel):
    from copy import deepcopy

    original = _yaml
    changed = deepcopy(original(rel))
    monkeypatch.setattr(sys.modules[__name__], "_yaml", lambda path: changed if path == rel else original(path))
    return changed


@_NATIVE_WINDOWS_TOO
@pytest.mark.parametrize("lane,rel,job,name", _REQUIRED_STEP_CASES)
@pytest.mark.parametrize("mutation", ["disabled", "advisory", "no-command", "empty-selection"])
def test_replay_rejects_ineffective_required_step(monkeypatch, lane, rel, job, name, mutation):
    # The fork does not schedule these surfaces. Prove the shared guard against
    # the upstream repository the workflows still describe.
    monkeypatch.setenv("GITHUB_REPOSITORY", "NousResearch/hermes-agent")
    lanes = cc.classify([])
    assert all(_consumers_reached(_ci_run(lanes), lane).values())
    workflow = _mutated_yaml(monkeypatch, rel)
    step = next(s for s in workflow["jobs"][job]["steps"] if s.get("name", "").startswith(name))
    if mutation == "disabled":
        step["if"] = "${{ false }}"
    elif mutation == "advisory":
        step["continue-on-error"] = "${{ true }}"
    elif mutation == "no-command":
        # Keep every old substring/regex check satisfied, but execute no tests.
        step["run"] = "if false; then\n" + step["run"] + "\nfi\n"
    elif job == "os-tests":
        step["run"] = step["run"].replace('"${{ matrix.marker }}"', '"macos"')
    elif job == "update":
        for cell in workflow["jobs"][job]["strategy"]["matrix"]["include"]:
            cell["specs"] = "e2e/update/absent.spec.ts"
    else:
        step["run"] = step["run"].replace("tests/e2e", "tests/absent-e2e")
    with pytest.raises(AssertionError):
        reached = _consumers_reached(_ci_run(lanes), lane)
        assert all(reached.values()), reached


def test_selection_receipt_does_not_require_the_native_jobs_venv(tmp_path):
    workflow = _yaml(".github/workflows/fork-tests.yml")
    step = next(s for s in workflow["jobs"]["e2e-upgrade"]["steps"]
                if s.get("name", "").startswith("Run upgrade e2e tests"))
    rel = "tests/e2e/core/upgrade/test_owned.py"
    test_file = tmp_path / rel
    test_file.parent.mkdir(parents=True)
    test_file.write_text("def test_owned(): pass\n", encoding="utf-8")
    ctx = {"matrix": {"shard": "core", "files": ["test_owned.py"]}, "inputs": {}}
    assert workflow_steps.selected_files(step, ctx, tmp_path) == {rel}


@_NATIVE_WINDOWS_TOO
def test_replay_uses_executed_gate_output(monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", "NousResearch/hermes-agent")
    path = "apps/desktop/electron/handoff-result.ts"
    if not all(_consumers_reached(_ci_run(_real_classifier([path])), "desktop_updater").values()):
        pytest.skip("selected_jobs does not start tests-os for a desktop-updater-only change")
    assert all(_consumers_reached(_ci_run(_real_classifier([path])), "desktop_updater").values())
    workflow = _mutated_yaml(monkeypatch, ".github/workflows/fork-ci.yml")
    gate = next(s for s in workflow["jobs"]["detect"]["steps"] if s.get("id") == "gate-lanes")
    needle = "    for lane, value in values.items():"
    assert needle in gate["run"]
    gate["run"] = gate["run"].replace(needle, "    values['desktop_updater'] = 'false'\n" + needle)
    with pytest.raises(AssertionError):
        test_update_owner_change_dispatches_its_suites_end_to_end(path, ("desktop_updater",))


_PROBE_STEP = {"run": r'''python3 -c 'import sys; print("py3=" + sys.executable)' >> "$GITHUB_OUTPUT"
python -c 'import sys; print("py=" + sys.prefix)' >> "$GITHUB_OUTPUT"
echo "tools=$(printf 'b\na\n' | sort | tr -d '\r' | paste -sd , -)$(find . -maxdepth 0)" >> "$GITHUB_OUTPUT"
'''}


# -- ownership: the update entry points' real imports ---------------------------------------

_SKIP_DIRS = {".git", ".venv", "venv", "node_modules", ".worktrees", "tests", "__pycache__"}
# The docs app is a static site generator tree (scripts + content), not product Python.
_SKIP_PATHS = ("apps/docs",)


def _product_python() -> list[Path]:
    """Product modules where they live; a file left at a path ``MOVES`` maps elsewhere only forwards."""
    out = []
    for dirpath, dirnames, filenames in os.walk(_REPO):
        rel = os.path.relpath(dirpath, _REPO)
        if rel != "." and any(rel == p or rel.startswith(p + "/") for p in _SKIP_PATHS):
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".")]
        out += [Path(dirpath) / f for f in filenames if f.endswith(".py")]
    return [p for p in out if current_path(rel := p.relative_to(_REPO).as_posix()) == rel]


def _module_file(module: str) -> Path | None:
    base = _REPO / current_module(module).replace(".", "/")
    for candidate in (base.with_suffix(".py"), base / "__init__.py"):
        if candidate.is_file():
            return candidate
    return None


@cache
def _imports(path: Path) -> frozenset[str]:
    """Repo modules ``path`` imports anywhere (module level or lazily in a function), by original path."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
    except (SyntaxError, UnicodeDecodeError):
        return frozenset()
    package = path.relative_to(_REPO).with_suffix("").parts[:-1]
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                parts = list(package[: len(package) - (node.level - 1)])
                base = ".".join([*parts, base] if base else parts)
            names.add(base)
            names.update(f"{base}.{a.name}" for a in node.names)
    # Importing a.b.c runs a/__init__.py and a/b/__init__.py first.
    names |= {".".join(n.split(".")[:i]) for n in names for i in range(1, n.count(".") + 1)}
    found = set()
    for name in names:
        target = _module_file(name)
        if target is not None and target != path:
            found.add(original_path(target.relative_to(_REPO).as_posix()))
    return frozenset(found)


def _entry_modules(prefixes: tuple[str, ...]) -> list[Path]:
    hits = [p for p in _product_python() if original_path(p.relative_to(_REPO).as_posix()).startswith(prefixes)]
    assert hits, f"no module matches {prefixes}: the entry-point list went stale"
    return sorted(hits)


@cache
def _importers() -> dict[str, int]:
    counts: dict[str, int] = {}
    for path in _product_python():
        for target in _imports(path):
            counts[target] = counts.get(target, 0) + 1
    return counts


def _unowned(entries: tuple[str, ...], lane: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for module in _entry_modules(entries):
        for target in _imports(module):
            if not cc.classify([target])[lane] and target not in cc._SHARED_HUBS:
                out.setdefault(target, []).append(module.relative_to(_REPO).as_posix())
    return out


# -- ownership: the JavaScript compilers an update runs -------------------------------------

_SCRIPT_LITERAL = re.compile(r"""["']((?:scripts/build|apps/desktop/scripts)/[\w./-]+\.(?:mjs|js|py|ps1))["']""")
_ESM_IMPORT = re.compile(r"""(?:from|import)\s*\(?\s*['"](\.{1,2}/[^'"]+)['"]""")
_STEP = re.compile(r"""step\(\s*['"]([\w./-]+\.mjs)['"]""")


def _js_closure(seeds: set[str]) -> set[str]:
    seen: set[str] = set()
    stack = list(seeds)
    while stack:
        rel = stack.pop()
        if rel in seen:
            continue
        path = _REPO / rel
        assert path.is_file(), f"{rel} is referenced on the update path but does not exist"
        seen.add(rel)
        if not rel.endswith((".mjs", ".js")):
            continue
        text = path.read_text(encoding="utf-8-sig")
        for spec in _ESM_IMPORT.findall(text):
            target = (path.parent / spec).resolve()
            if target.is_file() and _REPO in target.parents:
                stack.append(target.relative_to(_REPO).as_posix())
        stack += _STEP.findall(text)
    return seen


def _python_script_seeds(entries: tuple[str, ...]) -> set[str]:
    seeds = set()
    for module in _entry_modules(entries):
        seeds |= set(_SCRIPT_LITERAL.findall(module.read_text(encoding="utf-8-sig")))
    return seeds


# -- strict acceptance: the dispatch input reaches every E2E suite's environment ------------

_STRICT_STEPS = (
    (("tests", "e2e"), ".github/workflows/fork-tests.yml", "e2e", "Run e2e tests"),
    (("tests", "e2e-upgrade"), ".github/workflows/fork-tests.yml", "e2e-upgrade", "Run upgrade e2e tests"),
    (("tests-os", "e2e-windows"), ".github/workflows/tests-os.yml", "e2e-windows", "Run Windows E2E suite"),
    (("tests-os", "install-update-e2e", "install-update"), ".github/workflows/windows-install-update-e2e.yml",
     "install-update", "Run Windows install + update E2E"),
)


def _strict_env(run: dict, path: tuple[str, ...], rel: str, job: str, step_name: str) -> str:
    node = _reached(run, *path)
    assert node is not None, f"{'/'.join(path)} did not run"
    step = next(s for s in _yaml(rel)["jobs"][job]["steps"] if str(s.get("name", "")).startswith(step_name))
    assert _selected_test_files(node, step_name)
    return gha.to_string(gha.render(step["env"]["HERMES_E2E_STRICT_ACCEPTANCE"], node["ctx"]))


@pytest.mark.parametrize("value", ["upd-txn", "1"])
def test_strict_acceptance_dispatch_reaches_every_e2e_suite(value):
    """`gh workflow run ci.yaml -f strict_acceptance=upd-txn` (the batch's acceptance run)."""
    lanes = cc.classify([])  # a dispatch has no diff: every lane on
    run = _run_workflow(".github/workflows/fork-ci.yml", inputs={"release": False, "strict_acceptance": value},
                        detect=_detect_outputs(lanes), event_name="workflow_dispatch")
    if _fork_leaves_unshipped("e2e"):
        for path, _rel, _job, _step in _STRICT_STEPS:
            assert _reached(run, *path) is None, f"fork started unshipped {'/'.join(path)}"
        return
    for path, rel, job, step in _STRICT_STEPS:
        assert _strict_env(run, path, rel, job, step) == value, "/".join(path)


@pytest.mark.parametrize("event_name", ["pull_request", "push"])
def test_pull_requests_and_main_pushes_never_run_e2e(event_name):
    """E2E suites run only on a release run or a manual dispatch, whatever the diff or labels select."""
    lanes = cc.classify([], run_e2e=True)  # every lane on, as a label or an update-path diff would
    run = _run_workflow(".github/workflows/fork-ci.yml", inputs={}, detect=_detect_outputs(lanes, event_name),
                        event_name=event_name)
    for lane in ("e2e", "e2e_upgrade", "e2e_desktop_update"):
        assert not any(_consumers_reached(run, lane).values()), f"{event_name}: {lane} ran"
    assert "e2e-desktop-core" not in run
    assert "tests" in run  # the unit lane still runs
    if _fork_leaves_unshipped("e2e"):
        assert "tests-os" not in run  # OS runners are not a fork surface
    else:
        assert "tests-os" in run


def test_a_canary_e2e_run_reaches_every_e2e_suite():
    """canary-e2e.yml calls ci.yaml from a workflow_run event, so only its release input opens E2E."""
    call = _yaml(".github/workflows/canary-e2e.yml")["jobs"]["ci"]
    ctx = {"needs": {"resolve": {"outputs": {"commit": "0" * 40}}}}
    inputs = _inputs_for(".github/workflows/ci.yaml", {k: gha.render(v, ctx) for k, v in call["with"].items()})
    run = _run_workflow(".github/workflows/ci.yaml", inputs=inputs,
                        detect=_detect_outputs(cc.classify([]), "workflow_run", inputs), event_name="workflow_run")
    for lane in ("e2e", "e2e_upgrade", "e2e_desktop_update"):
        reached = _consumers_reached(run, lane)
        assert reached and all(reached.values()), f"{lane}: {reached}"
    assert "e2e-desktop-core" in run


def test_windows_install_update_dispatch_alone_sets_strict():
    jobs = _run_workflow(".github/workflows/windows-install-update-e2e.yml",
                         inputs={"strict_acceptance": "upd-txn"})
    assert _strict_env({"w": {"jobs": jobs}}, ("w", "install-update"),
                       ".github/workflows/windows-install-update-e2e.yml", "install-update",
                       "Run Windows install + update E2E") == "upd-txn"
    assert "workflow_dispatch" in _on(_yaml(".github/workflows/windows-install-update-e2e.yml"))


def test_windows_install_update_runs_every_journey_file():
    """One job per journey file: across the planned matrix, every test file of the suite runs."""
    jobs = _run_workflow(".github/workflows/windows-install-update-e2e.yml", inputs={})
    selected = _selected_test_files(jobs["install-update"], "Run Windows install + update E2E")
    suite = _REPO / "tests/e2e/core/windows_update"
    assert selected == {p.relative_to(_REPO).as_posix() for p in suite.rglob("test_*.py")}


def test_windows_arm64_is_path_gated_on_prs_and_fails_open_on_push_and_release(monkeypatch):
    # The fork does not schedule tests-os; prove the gating against the upstream repository.
    monkeypatch.setenv("GITHUB_REPOSITORY", "NousResearch/hermes-agent")
    pr_plain = _run_workflow(
        ".github/workflows/fork-ci.yml", inputs={},
        detect=_detect_outputs(cc.classify(["agent/x.py"]), "pull_request"),
        event_name="pull_request",
    )
    assert _reached(pr_plain, "tests-os", "os-tests") is not None
    assert _reached(pr_plain, "tests-os", "os-tests-win-arm64") is None

    pr_arm64 = _run_workflow(
        ".github/workflows/fork-ci.yml", inputs={},
        detect=_detect_outputs(cc.classify(["pm/packages.py"]), "pull_request"),
        event_name="pull_request",
    )
    assert _reached(pr_arm64, "tests-os", "os-tests-win-arm64") is not None

    push_main = _run_workflow(
        ".github/workflows/fork-ci.yml", inputs={},
        detect=_detect_outputs(cc.classify([]), "push"),
        event_name="push",
    )
    assert _reached(push_main, "tests-os", "os-tests-win-arm64") is not None

    release_run = _run_workflow(
        ".github/workflows/fork-ci.yml", inputs={"release": True},
        detect=_detect_outputs(cc.classify(["agent/x.py"]), "workflow_dispatch", {"release": True}),
        event_name="workflow_dispatch",
    )
    assert _reached(release_run, "tests-os", "os-tests-win-arm64") is not None
