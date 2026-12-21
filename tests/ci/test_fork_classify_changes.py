"""Fork-only: the fork's change classifier (scripts/ci/fork_classify_changes.py).

Nous's classifier and its tests (tests/ci/test_classify_changes.py) are byte-identical to Nous.
The fork runs a wrapper that keeps every Nous lane and adds the lanes only the fork reads; these
tests hold the wrapper to that, and rerun Nous's wiring invariants on the fork's own workflows.
"""
from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ci import classify_changes as nous
from scripts.ci import fork_classify_changes as fork
from tests.ci import test_classify_changes as nous_tests

_REPO = Path(__file__).resolve().parents[2]
FORK_LANES = ("mcp_catalog", "ci_review", "installer", "os_tests", "upgrade")

# Changed files -> the fork lanes they turn on besides ``upgrade`` (always on without the fork policy).
FORK_LANE_CASES = {
    ('plugins/platforms/whatsapp/adapter.py',): ('os_tests',),
    ('pyproject.toml',): ('os_tests',),
    ('uv.lock',): ('os_tests',),
    ('tests/agent/test_foo.py',): ('os_tests',),
    ('scripts/install.ps1',): ('installer', 'os_tests'),
    ('scripts/tests/test-install-ps1-longpath.ps1',): ('installer', 'os_tests'),
    ('tests/scripts/install/test_install_ps1_managed_python_provenance.py',): ('os_tests',),
    ('scripts/desktop-update/windows.ps1',): ('os_tests',),
    ('scripts/desktop-update/ui.html',): ('os_tests',),
    ('tests/scripts/desktop_update/test_desktop_update_windows_progress.py',): ('os_tests',),
    ('apps/desktop/electron/updater-process.ts',): ('os_tests',),
    ('tests/conftest.py',): ('os_tests',),
    ('tests/_fixtures/platform_gating.py',): ('os_tests',),
    ('tests/agent/test_foo.py', 'agent/x.py'): ('os_tests',),
    ('evil.pth',): ('ci_review',),
    ('apps/desktop/oxlint.config.ts',): ('ci_review',),
    ('oxlint.config.shared.mts',): ('ci_review',),
    ('ui-tui/oxlint.config.ts',): ('ci_review',),
    ('web/oxlint.config.ts',): ('ci_review',),
    ('apps/shared/oxlint.config.ts',): ('ci_review',),
    ('apps/bootstrap-installer/oxlint.config.ts',): ('ci_review',),
    ('.oxfmtrc.json',): ('ci_review',),
    ('terminal_backends/ssh.py',): ('os_tests',),
    ('terminal_backends/docker.py',): ('os_tests',),
    ('tests/e2e/core/sqlite/test_torture.py',): ('os_tests',),
    ('tests/e2e/core/upgrade/pm/test_pm_lifecycle.py',): ('os_tests',),
    ('hermes_cli/update_cmd_git.py',): ('os_tests',),
    ('pm/environments.py',): ('os_tests',),
    ('hermes_platform/host/facts.py',): ('os_tests',),
    ('hermes_cli/main_desktop.py',): ('os_tests',),
    ('hermes_cli/windows_ssh_runtime.py',): ('os_tests',),
    ('scripts/windows-build-deps.ps1',): ('os_tests',),
    ('scripts/build/windows-deps.ps1',): ('os_tests',),
    ('hermes_cli/desktop_update_verify.py',): ('os_tests',),
    ('apps/desktop/electron/handoff-result.ts',): ('os_tests',),
    ('tests/docker/test_image_smoke.py',): ('os_tests',),
}


def _yaml(rel: str) -> dict:
    yaml = pytest.importorskip("hermes_yaml")
    return yaml.safe_load((_REPO / rel).read_text(encoding="utf-8-sig"))


@pytest.mark.parametrize("files,expected", nous_tests.CASES.values(), ids=nous_tests.CASES.keys())
def test_every_nous_lane_is_exactly_what_nous_decides(files, expected):
    # Nous's own cases, whatever they are after a sync: the wrapper may add lanes, never change one.
    lanes = fork.classify(files)
    assert {lane: lanes[lane] for lane in expected} == expected
    assert set(lanes) == set(expected) | set(FORK_LANES)


@pytest.mark.parametrize("files,on", FORK_LANE_CASES.items(), ids=[" ".join(f) for f in FORK_LANE_CASES])
def test_fork_lanes_follow_their_paths(files, on):
    lanes = fork.classify(list(files))
    assert {lane for lane in FORK_LANES if lanes[lane]} == {*on, "upgrade"}


@pytest.mark.parametrize("files", [[], ["", "  "], [".github/workflows/typecheck.yml"],
                                   [".github/actions/x/action.yml"], ["justfile"]])
def test_no_diff_or_a_ci_definition_runs_every_fork_lane_but_the_catalog_review(files):
    assert all(nous.classify(files).values()), "not one of Nous's run-everything cases any more"
    lanes = fork.classify(files)
    assert {lane: lanes[lane] for lane in FORK_LANES} == {
        "mcp_catalog": False, "ci_review": True, "installer": True, "os_tests": True, "upgrade": True}


@pytest.mark.parametrize("files", [["README.md"], ["gateway/run.py"], ["apps/desktop/src/app.tsx"]])
def test_run_e2e_label_reaches_nous_slow_lanes_through_the_wrapper(files):
    labelled = fork.classify(files, run_e2e=True)
    assert all(labelled[lane] for lane in nous_tests.SLOW_LANES)
    assert {k: labelled[k] for k in FORK_LANES} == {k: fork.classify(files)[k] for k in FORK_LANES}


@pytest.mark.parametrize("spec", ["windows", "macos", "posix", "any", "not linux"])
def test_modern_platform_marker_keeps_native_lanes(tmp_path: Path, spec: str) -> None:
    path = tmp_path / "tests" / "agent" / "test_runtime.py"
    path.parent.mkdir(parents=True)
    path.write_text(f'import pytest\n@pytest.mark.platforms("{spec}")\ndef test_runtime(): pass\n')
    assert fork.classify(["tests/agent/test_runtime.py"], fork=True, root=tmp_path)["os_tests"]


@pytest.mark.parametrize("path", [
    "hermes_cli/update_cmd.py", "hermes_cli/update_runtime.py",
    "pm/workspace.py", "tools/environments/local.py",
    "hermes_cli/_launchers.py", "scripts/build/launcher_wrapper.py",
])
def test_shared_update_and_runtime_paths_keep_native_lanes(path: str) -> None:
    assert fork.classify([path], fork=True)["os_tests"]


@pytest.mark.parametrize("path", [
    "gateway/platforms/telegram.py", "plugins/kanban/commands.py",
    "tests/agent/test_skill_bundles.py",
])
def test_known_backend_only_change_omits_fork_upgrade(path: str) -> None:
    lanes = fork.classify([path], fork=True)
    assert lanes["python"]
    assert not lanes["upgrade"]


@pytest.mark.parametrize("path", [
    "hermes_cli/update_cmd.py", "scripts/install.sh", "pm/workspace.py",
    "tools/environments/local.py", "pyproject.toml", "uv.lock",
    "tests/conftest.py", ".github/workflows/tests.yml", "Makefile",
])
def test_shared_or_unknown_change_keeps_fork_upgrade(path: str) -> None:
    assert fork.classify([path], fork=True)["upgrade"]


def test_unrelated_backend_file_cannot_hide_an_installer_change() -> None:
    lanes = fork.classify(["gateway/platforms/telegram.py", "scripts/install.sh"], fork=True)
    assert lanes["upgrade"] and lanes["bootstrap"] and lanes["python"]


@pytest.mark.parametrize("path", ["scripts/ci/classify_changes.py", "scripts/ci/fork_classify_changes.py"])
def test_fork_ci_selection_plumbing_rearms_native_and_installer_lanes(path: str) -> None:
    lanes = fork.classify([path], fork=True)
    assert lanes["python"] and lanes["os_tests"]
    assert lanes["installer"] and lanes["bootstrap"] and lanes["upgrade"]


def test_an_instruction_file_runs_python_under_the_fork_policy_only() -> None:
    assert fork.classify(["tools/AGENTS.md"], fork=True)["python"]
    assert not fork.classify(["tools/AGENTS.md"])["python"]


def test_tables_the_wrapper_does_not_define_are_nous_tables() -> None:
    # Code that needs the classifier's tables can import the wrapper in its place.
    assert fork._SHARED_HUBS is nous._SHARED_HUBS
    assert fork.changed_paths is nous.changed_paths


def _run_main(monkeypatch, capsys, stdin: str, argv: list[str]) -> dict[str, str]:
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    monkeypatch.setattr(sys, "argv", ["fork_classify_changes.py", *argv])
    for name in ("GITHUB_OUTPUT", "GITHUB_EVENT_PATH", "REPO", "GITHUB_REPOSITORY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("EVENT_NAME", "pull_request_replay")  # never `pull_request`: no gh calls
    assert fork.main() == 0
    return dict(line.split("=", 1) for line in capsys.readouterr().out.splitlines() if "=" in line)


def test_main_prints_every_lane_and_the_review_file_list(monkeypatch, capsys):
    out = _run_main(monkeypatch, capsys, "evil.pth\ngateway/run.py\n", ["--fork"])
    lanes = fork.classify(["evil.pth", "gateway/run.py"], fork=True)
    assert {k: v for k, v in out.items() if k != "ci_review_files"} == {
        k: str(v).lower() for k, v in lanes.items()}
    assert json.loads(out["ci_review_files"]) == ["evil.pth"]


def test_main_without_the_fork_policy_keeps_upgrade_on(monkeypatch, capsys):
    out = _run_main(monkeypatch, capsys, "gateway/platforms/telegram.py\n", [])
    assert out["upgrade"] == "true" and "docker" in out


def test_every_lane_reaches_the_fork_composite_action():
    lanes = set(fork.classify(["run_agent.py"], fork=True))
    action_outputs = set(_yaml(".github/actions/fork-detect-changes/action.yml")["outputs"])
    assert lanes - action_outputs == set(), "lane(s) missing from the fork action's outputs"


def test_the_fork_action_runs_the_wrapper():
    action = (_REPO / ".github/actions/fork-detect-changes/action.yml").read_text(encoding="utf-8")
    assert "python3 -m scripts.ci.fork_classify_changes" in action
    assert "scripts.ci.classify_changes" not in action


def test_wrapper_runs_from_its_minimal_file_set(tmp_path):
    """An import outside this list fails detect in any job that checks out sparsely."""
    needed = ("scripts/__init__.py scripts/ci/__init__.py scripts/ci/classify_changes.py "
              "scripts/ci/fork_classify_changes.py hermes_agent/__init__.py hermes_agent/compat/ "
              "scripts/ci/list_os_marked_tests.py scripts/ci/fork_review_files.py scripts/ci/ci_policy.py "
              "scripts/ci/desktop_core_deflake.py")
    for rel in needed.split():
        if not (_REPO / rel).exists():
            continue  # namespace package: no __init__.py to copy
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        if (_REPO / rel).is_dir():
            shutil.copytree(_REPO / rel, tmp_path / rel, ignore=shutil.ignore_patterns("__pycache__"))
        else:
            shutil.copy2(_REPO / rel, tmp_path / rel)
    # -I -S: only this tree, never the repo or an installed copy, as on the runner.
    run = subprocess.run([sys.executable, "-I", "-S", "scripts/ci/fork_classify_changes.py", "--fork"],
                         cwd=tmp_path, input="gateway/__init__.py\n", capture_output=True, text=True,
                         timeout=60, check=False)
    assert run.returncode == 0, run.stderr
    assert {"python=true", "e2e_upgrade=true", "ci_review_files=[]"} <= set(run.stdout.splitlines())


def test_fork_ci_jobs_only_gate_on_detect_outputs_that_detect_declares():
    ci = _yaml(".github/workflows/fork-ci.yml")
    declared = set(ci["jobs"]["detect"]["outputs"])
    referenced: set[str] = set()
    for job in ci["jobs"].values():
        for expr in nous_tests._iter_if_expressions(job):
            referenced.update(re.findall(r"needs\.detect\.outputs\.(\w+)", expr))
    assert referenced, "found no detect-gated jobs — the walk is broken, not the wiring"
    assert referenced - declared == set(), "job(s) gate on an output detect never declares"


@pytest.mark.parametrize("job,called,lane", [
    ("tests", "fork-tests.yml", "e2e_upgrade"),
    ("tests-os", "tests-os.yml", "e2e_upgrade"),
    ("e2e-desktop-update", "e2e-desktop-update.yml", "e2e_desktop_update"),
    ("remote-backends", "fork-remote-backends.yml", "remote_backends"),
    ("catalog-tests", "fork-catalog-tests.yml", "catalog"),
])
def test_fork_suites_gate_the_merge_when_their_lane_fires(job, called, lane):
    """Each must reach ``all-checks-pass``, be gated on its lane or on the fork's selected
    jobs, and never be ``continue-on-error``: a red shard has to block the PR it ran for."""
    ci = _yaml(".github/workflows/fork-ci.yml")["jobs"]
    assert ci[job]["uses"] == f"./.github/workflows/{called}"
    gate = ci[job].get("if", "") + json.dumps(ci[job].get("with") or {})
    if lane not in gate and f"['{job}']" in gate:
        assert "selected_jobs" in gate
    else:
        assert lane in gate, f"fork-ci.yml::{job} is not gated on {lane}"
    assert job in ci["all-checks-pass"]["needs"]
    for name, body in _yaml(f".github/workflows/{called}")["jobs"].items():
        assert not body.get("continue-on-error"), f"{called}::{name} cannot fail the merge"
