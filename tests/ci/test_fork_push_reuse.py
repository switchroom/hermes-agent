"""Fork-only: a push to main reuses the merge queue's proof of the same commit."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.ci import ci_policy, fork_push_reuse as reuse

REPO = "switchroom/hermes-agent"
SHA = "a" * 40
RUN_ID = 4242


def _run(**over: Any) -> dict[str, Any]:
    run = {
        "id": RUN_ID,
        "run_attempt": 1,
        "event": "merge_group",
        "head_sha": SHA,
        "head_branch": f"gh-readonly-queue/main/pr-9-{'b' * 40}",
        "path": ".github/workflows/fork-ci.yml",
        "status": "completed",
        "conclusion": "success",
        "created_at": "2026-12-12T01:00:00Z",
        "html_url": f"https://github.com/{REPO}/actions/runs/{RUN_ID}",
        "repository": {"full_name": REPO},
        "head_repository": {"full_name": REPO},
    }
    run.update(over)
    return run


def _job(name: str, conclusion: str = "success", **over: Any) -> dict[str, Any]:
    job = {
        "name": name,
        "status": "completed",
        "conclusion": conclusion,
        "run_id": RUN_ID,
        "run_attempt": 1,
        "head_sha": SHA,
    }
    job.update(over)
    return job


def _good_jobs() -> list[dict[str, Any]]:
    return [
        _job("Detect affected areas"),
        _job("Python tests / Run tests (1, 16)"),
        _job("Python lints / Python lints"),
        _job("JS & TS checks / JS & TS checks (checks)"),
        _job("Rust tests", "skipped"),
        _job("Image required checks pass"),
        _job("All required checks pass"),
    ]


def _api(runs: list[dict[str, Any]], jobs: list[dict[str, Any]]):
    def api(path: str) -> Any:
        if "/workflows/fork-ci.yml/runs" in path:
            assert "event=merge_group" in path and f"head_sha={SHA}" in path
            return {"workflow_runs": runs}
        if "/jobs" in path:
            assert f"/runs/{RUN_ID}/attempts/1/jobs" in path
            return {"jobs": jobs if "page=1" in path else []}
        raise AssertionError(path)

    return api


def _find(runs, jobs, sha: str = SHA) -> str | None:
    return reuse.find_proof(REPO, sha, _api(runs, jobs), log=lambda _m: None)


def test_green_queue_run_of_the_exact_commit_is_reused() -> None:
    assert _find([_run()], _good_jobs()) == f"https://github.com/{REPO}/actions/runs/{RUN_ID}"


@pytest.mark.parametrize("sha", ["", "main", "a" * 39, "A" * 40, "a" * 41])
def test_only_a_full_lowercase_sha_is_looked_up(sha: str) -> None:
    def boom(_path: str) -> Any:
        raise AssertionError("no lookup for a malformed SHA")

    assert reuse.find_proof(REPO, sha, boom, log=lambda _m: None) is None


@pytest.mark.parametrize(
    "run",
    [
        _run(event="push"),
        _run(head_sha="c" * 40),
        _run(path=".github/workflows/ci.yaml"),
        _run(head_branch="feature/x"),
        _run(head_branch="gh-readonly-queue/other/pr-1-x"),
        _run(repository={"full_name": "fork/hermes-agent"}),
        _run(head_repository={"full_name": "fork/hermes-agent"}),
        _run(status="in_progress", conclusion=None),
        _run(conclusion="failure"),
        _run(conclusion="cancelled"),
        _run(run_attempt=0),
    ],
)
def test_a_run_that_is_not_a_finished_green_queue_run_of_this_repo_is_not_proof(run: dict[str, Any]) -> None:
    assert _find([run], _good_jobs()) is None


def test_no_queue_run_means_a_full_run() -> None:
    assert _find([], _good_jobs()) is None


def test_the_newest_queue_run_decides_over_an_older_green_one() -> None:
    older = _run(id=1, created_at="2026-12-12T00:00:00Z")
    newer = _run(conclusion="failure", created_at="2026-12-12T02:00:00Z")
    assert _find([older, newer], _good_jobs()) is None


@pytest.mark.parametrize("bad", ["failure", "cancelled", "timed_out", "action_required", None])
def test_any_failed_or_unfinished_lane_job_blocks_reuse(bad: str | None) -> None:
    jobs = _good_jobs() + [_job("Catalog tests / Catalog tests", bad or "success", status="queued" if bad is None else "completed")]
    if bad is None:
        jobs[-1]["conclusion"] = None
    assert _find([_run()], jobs) is None


@pytest.mark.parametrize("missing", ["Image required checks pass", "All required checks pass"])
def test_both_aggregate_jobs_must_be_present_and_green(missing: str) -> None:
    jobs = [j for j in _good_jobs() if j["name"] != missing]
    assert _find([_run()], jobs) is None
    skipped = [dict(j, conclusion="skipped") if j["name"] == missing else j for j in _good_jobs()]
    assert _find([_run()], skipped) is None


@pytest.mark.parametrize("lane", ["Python tests / Run tests", "Python lints", "JS & TS checks"])
def test_a_queue_run_that_skipped_a_lane_proves_nothing_about_it(lane: str) -> None:
    jobs = [dict(j, conclusion="skipped") if j["name"].startswith(lane) else j for j in _good_jobs()]
    assert _find([_run()], jobs) is None
    jobs = [j for j in _good_jobs() if not j["name"].startswith(lane)]
    assert _find([_run()], jobs) is None


@pytest.mark.parametrize("field,value", [("run_id", 1), ("run_attempt", 2), ("head_sha", "d" * 40)])
def test_jobs_from_another_run_attempt_or_commit_are_rejected(field: str, value: Any) -> None:
    jobs = _good_jobs()
    jobs[1] = dict(jobs[1], **{field: value})
    assert _find([_run()], jobs) is None


def test_duplicate_aggregate_jobs_are_ambiguous() -> None:
    assert _find([_run()], _good_jobs() + [_job("All required checks pass")]) is None


def test_api_errors_and_malformed_payloads_fail_closed() -> None:
    def failing(_path: str) -> Any:
        raise RuntimeError("rate limited")

    assert reuse.find_proof(REPO, SHA, failing, log=lambda _m: None) is None
    assert reuse.find_proof(REPO, SHA, lambda _p: {"workflow_runs": "nope"}, log=lambda _m: None) is None
    assert reuse.find_proof(REPO, SHA, lambda _p: [], log=lambda _m: None) is None


def test_main_writes_reused_and_the_proof_url(tmp_path: Path) -> None:
    out = tmp_path / "out"
    env = {"REPO": REPO, "SHA": SHA, "GITHUB_OUTPUT": str(out)}
    assert reuse.main(env, _api([_run()], _good_jobs())) == 0
    assert out.read_text(encoding="utf-8-sig").splitlines() == [
        "reused=true",
        f"proof_url=https://github.com/{REPO}/actions/runs/{RUN_ID}",
    ]


def test_main_without_proof_writes_reused_false_and_still_succeeds(tmp_path: Path) -> None:
    out = tmp_path / "out"
    env = {"REPO": REPO, "SHA": SHA, "GITHUB_OUTPUT": str(out)}
    assert reuse.main(env, _api([], [])) == 0
    assert out.read_text(encoding="utf-8-sig").splitlines() == ["reused=false"]


# --- policy: what a reused push selects ------------------------------------------------------

_LANES = {lane: "true" for lane in (
    "python", "python_prod", "frontend", "site", "scan", "deps", "uv_lock", "npm_lock", "installer",
    "bootstrap", "desktop_updater", "windows_arm64", "rust", "catalog", "docker_meta",
    "remote_backends", "mcp_catalog", "e2e", "e2e_upgrade", "e2e_desktop_core",
    "e2e_desktop_update", "ci_review", "upgrade",
)}


def test_all_jobs_matches_the_policy_keys() -> None:
    plain = ci_policy.selected_jobs(_LANES, ci_policy.FORK, "push")
    assert set(plain) == set(ci_policy._ALL_JOBS)


def test_a_reused_fork_push_keeps_only_detect_and_the_cheap_guards() -> None:
    selected = ci_policy.selected_jobs(_LANES, ci_policy.FORK, "push", reused=True)
    assert {name for name, on in selected.items() if on} == _REUSED_ON


# detect, the cheap guards, and the Nous ancestry check: a squash is a property of the
# landed graph, which the queue proof of the tree does not cover.
_REUSED_ON = {"detect", "repo-guards", "upstream-ancestry"}


@pytest.mark.parametrize("event", ["pull_request", "merge_group", "workflow_dispatch", "schedule"])
def test_reuse_never_narrows_any_other_event(event: str) -> None:
    assert ci_policy.selected_jobs(_LANES, ci_policy.FORK, event, reused=True) == ci_policy.selected_jobs(
        _LANES, ci_policy.FORK, event
    )


def test_reuse_never_narrows_upstream() -> None:
    upstream = "NousResearch/hermes-agent"
    assert ci_policy.selected_jobs(_LANES, upstream, "push", reused=True) == ci_policy.selected_jobs(
        _LANES, upstream, "push"
    )


def test_a_reused_selection_still_gates_every_unselected_job_to_success_or_skipped() -> None:
    selected = ci_policy.selected_jobs(_LANES, ci_policy.FORK, "push", reused=True)
    needs = {name: {"result": "skipped"} for name in selected}
    for name in _REUSED_ON:
        needs[name] = {"result": "success"}
    assert not ci_policy.evaluate_needs(needs, selected).failed
    needs["repo-guards"] = {"result": "failure"}
    assert ci_policy.evaluate_needs(needs, selected).failed == ["repo-guards"]
    # A lane that fails even though it was not selected still fails the gate.
    needs["repo-guards"] = {"result": "success"}
    needs["tests"] = {"result": "failure"}
    assert ci_policy.evaluate_needs(needs, selected).failed == ["tests"]


def test_the_select_step_only_trusts_the_exact_string_true(monkeypatch, capsys) -> None:
    import json

    monkeypatch.setenv("LANES", json.dumps(_LANES))
    monkeypatch.setenv("REPO", ci_policy.FORK)
    monkeypatch.setenv("EVENT_NAME", "push")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.setattr(sys, "argv", ["ci_policy.py", "--select"])
    for value, narrowed in (("true", True), ("True", False), ("1", False), ("", False)):
        monkeypatch.setenv("REUSED", value)
        ci_policy.main()
        selected = json.loads(capsys.readouterr().out.strip().removeprefix("selected_jobs="))
        assert (sum(selected.values()) == len(_REUSED_ON)) is narrowed


# --- workflow wiring ---------------------------------------------------------------------------


def _wf(name: str) -> dict[str, Any]:
    return yaml.safe_load((ROOT / ".github/workflows" / name).read_text(encoding="utf-8-sig"))


def test_the_detect_job_runs_the_reuse_step_for_fork_pushes_only_and_feeds_the_selector() -> None:
    steps = _wf("fork-ci.yml")["jobs"]["detect"]["steps"]
    by_id = {s.get("id"): (i, s) for i, s in enumerate(steps)}
    reuse_index, reuse_step = by_id["reuse"]
    select_index, select_step = by_id["select-jobs"]
    assert reuse_index < select_index
    cond = reuse_step["if"]
    assert "github.event_name == 'push'" in cond and "switchroom/hermes-agent" in cond and "inputs.release != true" in cond
    assert reuse_step["run"] == "python3 scripts/ci/fork_push_reuse.py"
    assert reuse_step["env"]["SHA"] == "${{ github.sha }}"
    assert select_step["env"]["REUSED"] == "${{ steps.reuse.outputs.reused }}"
    assert _wf("fork-ci.yml")[True]["push"]["branches"] == ["main"]


def test_the_orchestrator_runs_on_merge_group_and_nightly_with_its_own_concurrency_group() -> None:
    triggers = _wf("fork-ci.yml")[True]
    assert triggers["merge_group"]["types"] == ["checks_requested"]
    assert triggers["schedule"] == [{"cron": "47 3 * * *"}]
    group = _wf("fork-ci.yml")["concurrency"]["group"]
    assert group.startswith("fork-ci-")
    assert "github.event_name == 'schedule' && 'nightly'" in group
    # A push must never cancel the nightly full run, nor the reverse.
    assert "schedule" not in _wf("fork-ci.yml")["concurrency"]["cancel-in-progress"]


def test_the_image_gate_reads_the_fork_orchestrator_and_its_image_aggregate() -> None:
    text = (ROOT / ".github/workflows/fork-agent-image.yml").read_text(encoding="utf-8-sig")
    assert '--workflow "fork-ci.yml"' in text
    assert '--workflow-path ".github/workflows/fork-ci.yml"' in text
    assert '--required-job "Image required checks pass"' in text
    assert "ci.yaml" not in text.replace("fork-ci.yml", "")


def test_the_reuse_script_names_the_orchestrator_the_gate_reads() -> None:
    assert reuse.WORKFLOW_FILE == "fork-ci.yml" and reuse.WORKFLOW_PATH == ".github/workflows/fork-ci.yml"
    assert set(reuse.AGGREGATE_JOBS) == {
        _wf("fork-ci.yml")["jobs"][job]["name"] for job in ("all-checks-pass", "image-checks-pass")
    }


def test_upstream_ci_and_label_rerun_are_disabled_not_edited() -> None:
    disabled = {
        line.split("#", 1)[0].strip()
        for line in (ROOT / "scripts/ci/fork_disabled_workflows.txt").read_text(encoding="utf-8-sig").splitlines()
    }
    assert {"ci.yaml", "label-rerun.yml"} <= disabled
    assert (ROOT / ".github/workflows/fork-ci.yml").is_file()
    assert (ROOT / ".github/workflows/fork-label-rerun.yml").is_file()


def test_the_nightly_run_and_durations_merge_keep_main_caches_fresh() -> None:
    merge = _wf("test-durations-merge.yml")
    assert merge[True]["workflow_run"]["workflows"] == ["Fork CI"]
    assert "'schedule'" in merge["jobs"]["merge"]["if"]
    tests = (ROOT / ".github/workflows/fork-tests.yml").read_text(encoding="utf-8-sig")
    assert "github.event_name == 'push' && github.ref == 'refs/heads/main'" not in tests
    assert "(github.event_name == 'push' || github.event_name == 'schedule') && github.ref == 'refs/heads/main'" in tests


def test_the_lint_baseline_is_saved_even_when_a_push_skips_the_lint_lane() -> None:
    workflow = _wf("fork-lint-baseline.yml")
    assert workflow[True]["push"]["branches"] == ["main"]
    steps = workflow["jobs"]["baseline"]["steps"]
    text = "\n".join(str(s.get("run", "")) + str(s.get("uses", "")) for s in steps)
    assert "lint_baseline.py key" in text and "lint_baseline.py generate" in text
    assert "actions/cache/save@" in text
    # Same key function lint.yml uses, so PR lint restores exactly this entry.
    lint = (ROOT / ".github/workflows/fork-lint.yml").read_text(encoding="utf-8-sig")
    assert 'lint_baseline.py key --base-sha "$(git rev-parse HEAD)"' in lint
    assert 'lint_baseline.py key --base-sha "$(git rev-parse HEAD)"' in "\n".join(str(s.get("run", "")) for s in steps)


def test_the_reused_test_lane_name_matches_what_the_lane_reports() -> None:
    name = f"{_wf('fork-ci.yml')['jobs']['tests']['name']} / {_wf('fork-tests.yml')['jobs']['test']['name']}"
    assert name == reuse.REQUIRED_LANE_PREFIXES[0]
