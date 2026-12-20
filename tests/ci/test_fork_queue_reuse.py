"""Fork-only: a merge-queue run skips the Python tests its exact tree already passed."""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.ci import ci_policy, fork_push_reuse, fork_queue_reuse as reuse

REPO = "switchroom/hermes-agent"
NOW = datetime.now(UTC).replace(microsecond=0)
QUEUE = "1" * 40  # the queue commit under test
BASE = "2" * 40  # main, its first parent
PR_HEAD = "3" * 40  # the queued PR's head, its second parent
PR_MERGE = "4" * 40  # refs/pull/7/merge, what the PR run tested
OLD_QUEUE = "5" * 40  # an earlier queue commit
TREE = "a" * 40
OTHER_TREE = "b" * 40
PR_RUN, OLD_QUEUE_RUN, OWN_RUN = 100, 200, 300
SHARDS = 4


def _at(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%SZ")


def _workflows(sha: str, ref: str) -> list[dict[str, str]]:
    return [
        {"path": f"{REPO}/.github/workflows/{name}@{sha}", "sha": sha, "ref": ref}
        for name in ("fork-tests.yml", "fork-lint.yml")
    ] + [{"path": "google/osv-scanner-action/.github/workflows/x.yml@" + "9" * 40, "sha": "9" * 40}]


def _run(run_id: int, event: str, head_sha: str, **over: Any) -> dict[str, Any]:
    pr = event == "pull_request"
    run = {
        "id": run_id,
        "run_attempt": 1,
        "event": event,
        "head_sha": head_sha,
        "head_branch": "feature/x" if pr else f"gh-readonly-queue/main/pr-7-{BASE}",
        "path": ".github/workflows/fork-ci.yml",
        "status": "completed",
        "conclusion": "success",
        "created_at": _at(NOW - timedelta(hours=1)),
        "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}",
        "repository": {"full_name": REPO},
        "head_repository": {"full_name": REPO},
        "referenced_workflows": _workflows(
            PR_MERGE if pr else head_sha,
            "refs/pull/7/merge" if pr else f"refs/heads/gh-readonly-queue/main/pr-7-{BASE}",
        ),
    }
    run.update(over)
    return run


def _jobs(run_id: int, head_sha: str, *, tests: bool = True) -> list[dict[str, Any]]:
    names = [
        "Detect affected areas",
        "Python lints / Python lints",
        "JS & TS checks / JS & TS checks (checks)",
        "Image required checks pass",
        "All required checks pass",
    ]
    names += [f"Python tests / Run tests ({n}, {SHARDS})" for n in range(1, SHARDS + 1)] if tests else []
    jobs = [
        {"name": name, "status": "completed", "conclusion": "success", "run_id": run_id, "run_attempt": 1, "head_sha": head_sha}
        for name in names
    ]
    if not tests:
        jobs.append(dict(jobs[0], name="Python tests", conclusion="skipped"))
    return jobs


class FakeGitHub:
    """The handful of read-only endpoints the lookup uses, served from plain dicts."""

    def __init__(self) -> None:
        self.commits: dict[str, tuple[str, list[str]]] = {
            QUEUE: (TREE, [BASE, PR_HEAD]),
            PR_MERGE: (TREE, [BASE, PR_HEAD]),
            OLD_QUEUE: (TREE, [BASE, PR_HEAD]),
        }
        self.changed: Any = [{"filename": "gateway/run.py"}]
        self.runs: dict[int, dict[str, Any]] = {}
        self.jobs: dict[int, list[dict[str, Any]]] = {}
        self.calls: list[str] = []

    def add(self, run: dict[str, Any], jobs: list[dict[str, Any]] | None = None) -> None:
        self.runs[run["id"]] = run
        self.jobs[run["id"]] = _jobs(run["id"], run["head_sha"]) if jobs is None else jobs

    def __call__(self, path: str) -> Any:
        self.calls.append(path)
        tail = path.removeprefix(f"repos/{REPO}/")
        if tail.startswith("git/commits/"):
            sha = tail.rsplit("/", 1)[1]
            tree, parents = self.commits[sha]
            return {"sha": sha, "tree": {"sha": tree}, "parents": [{"sha": p} for p in parents]}
        if tail.startswith("compare/"):
            assert tail == f"compare/{BASE}...{QUEUE}"
            return {"files": self.changed}
        if tail.startswith("actions/workflows/fork-ci.yml/runs?"):
            query = dict(pair.split("=") for pair in tail.split("?", 1)[1].split("&"))
            return {"workflow_runs": [
                dict(run, head_commit={"tree_id": self.commits.get(run["head_sha"], ("", []))[0]})
                for run in self.runs.values()
                if run["event"] == query["event"] and query.get("head_sha") in (None, run["head_sha"])
            ]}
        if "/attempts/" in tail:
            run_id = int(tail.split("/")[2])
            assert f"/attempts/{self.runs[run_id]['run_attempt']}/jobs" in tail
            return {"jobs": self.jobs[run_id] if "page=1" in tail else []}
        if tail.startswith("actions/runs/"):
            return self.runs[int(tail.rsplit("/", 1)[1])]
        raise AssertionError(path)


def _pr_proof() -> FakeGitHub:
    """Main has not moved: the PR's run tested the very tree the queue built."""
    gh = FakeGitHub()
    gh.add(_run(PR_RUN, "pull_request", PR_HEAD))
    return gh


def _queue_proof() -> FakeGitHub:
    """An earlier queue run tested the very tree this entry built."""
    gh = FakeGitHub()
    gh.add(_run(OLD_QUEUE_RUN, "merge_group", OLD_QUEUE))
    return gh


def _find(gh: FakeGitHub, sha: str = QUEUE) -> str | None:
    return reuse.find_tests_proof(REPO, sha, gh, exclude_run_id=OWN_RUN, now=NOW, log=lambda _m: None)


def _url(run_id: int) -> str:
    return f"https://github.com/{REPO}/actions/runs/{run_id}"


# --- what counts as proof ----------------------------------------------------------------------


def test_the_prs_own_green_run_of_the_identical_tree_is_proof() -> None:
    assert _find(_pr_proof()) == _url(PR_RUN)


def test_an_earlier_green_queue_run_of_the_identical_tree_is_proof() -> None:
    assert _find(_queue_proof()) == _url(OLD_QUEUE_RUN)


def test_a_pr_run_of_a_different_tree_is_not_proof() -> None:
    """Main moved after the PR run: the queue commit is a new tree and its tests run."""
    gh = _pr_proof()
    gh.commits[PR_MERGE] = (OTHER_TREE, ["6" * 40, PR_HEAD])
    assert _find(gh) is None


def test_the_tree_is_read_from_the_commit_the_run_tested_not_from_the_run_list() -> None:
    gh = _queue_proof()
    real_call = gh.__call__

    def lying_list(path: str) -> Any:
        payload = real_call(path)
        if "workflows/fork-ci.yml/runs?" in path:
            for run in payload["workflow_runs"]:
                run["head_commit"] = {"tree_id": TREE}
        return payload

    gh.commits[OLD_QUEUE] = (OTHER_TREE, [BASE, PR_HEAD])
    assert reuse.find_tests_proof(REPO, QUEUE, lying_list, now=NOW, log=lambda _m: None) is None


def test_the_run_asking_is_never_its_own_proof() -> None:
    gh = FakeGitHub()
    gh.add(_run(OWN_RUN, "merge_group", QUEUE))
    assert _find(gh) is None


@pytest.mark.parametrize(
    "over",
    [
        {"conclusion": "failure"},
        {"conclusion": "cancelled"},
        {"status": "in_progress", "conclusion": None},
        {"path": ".github/workflows/ci.yaml"},
        {"repository": {"full_name": "someone/hermes-agent"}},
        {"head_repository": {"full_name": "someone/hermes-agent"}},
        {"run_attempt": 0},
        {"created_at": _at(NOW - timedelta(days=3, seconds=1))},
        {"created_at": _at(NOW + timedelta(days=1))},
        {"created_at": "not a time"},
    ],
)
@pytest.mark.parametrize("event", ["pull_request", "merge_group"])
def test_a_run_that_is_not_a_recent_green_run_of_this_repo_is_not_proof(event: str, over: dict[str, Any]) -> None:
    gh = FakeGitHub()
    pr = event == "pull_request"
    gh.add(_run(PR_RUN if pr else OLD_QUEUE_RUN, event, PR_HEAD if pr else OLD_QUEUE, **over))
    assert _find(gh) is None


def test_a_queue_run_on_another_branch_family_is_not_proof() -> None:
    gh = FakeGitHub()
    gh.add(_run(OLD_QUEUE_RUN, "merge_group", OLD_QUEUE, head_branch="gh-readonly-queue/other/pr-1-x"))
    assert _find(gh) is None


def test_the_proof_age_limit_is_three_days() -> None:
    gh = FakeGitHub()
    gh.add(_run(PR_RUN, "pull_request", PR_HEAD, created_at=_at(NOW - timedelta(days=3))))
    assert _find(gh) == _url(PR_RUN)


@pytest.mark.parametrize(
    "workflows",
    [
        [],
        None,
        _workflows(PR_MERGE, "refs/pull/7/merge") + _workflows(OLD_QUEUE, "refs/pull/7/merge"),
        _workflows(PR_MERGE, "refs/pull/7/merge") + _workflows(PR_MERGE, "refs/heads/main"),
        _workflows(PR_MERGE, "refs/heads/feature/x"),
        _workflows(PR_MERGE, "refs/pull/7/head"),
        _workflows("main", "refs/pull/7/merge"),
    ],
)
def test_a_pr_run_must_name_exactly_one_tested_merge_commit(workflows: Any) -> None:
    gh = FakeGitHub()
    gh.add(_run(PR_RUN, "pull_request", PR_HEAD, referenced_workflows=workflows))
    assert _find(gh) is None


def test_a_queue_run_must_have_tested_its_own_queue_commit() -> None:
    gh = FakeGitHub()
    gh.add(_run(
        OLD_QUEUE_RUN, "merge_group", OLD_QUEUE,
        referenced_workflows=_workflows(PR_MERGE, f"refs/heads/gh-readonly-queue/main/pr-7-{BASE}"),
    ))
    assert _find(gh) is None


def _without(jobs: list[dict[str, Any]], name: str) -> list[dict[str, Any]]:
    return [job for job in jobs if job["name"] != name]


def _with(jobs: list[dict[str, Any]], target: str, **over: Any) -> list[dict[str, Any]]:
    return [dict(job, **over) if job["name"] == target else job for job in jobs]


_SHARD_2 = f"Python tests / Run tests (2, {SHARDS})"


@pytest.mark.parametrize(
    "broken",
    [
        lambda jobs: _without(jobs, _SHARD_2),
        lambda jobs: _with(jobs, _SHARD_2, conclusion="failure"),
        lambda jobs: _with(jobs, _SHARD_2, conclusion="skipped"),
        lambda jobs: _with(jobs, _SHARD_2, conclusion="cancelled"),
        lambda jobs: _with(jobs, _SHARD_2, status="in_progress", conclusion=None),
        lambda jobs: _with(jobs, _SHARD_2, name="Python tests / Run tests (2, 8)"),
        lambda jobs: _with(jobs, _SHARD_2, run_attempt=2),
        lambda jobs: _with(jobs, _SHARD_2, run_id=1),
        lambda jobs: _with(jobs, _SHARD_2, head_sha="d" * 40),
        lambda jobs: _without(jobs, "All required checks pass"),
        lambda jobs: _with(jobs, "Image required checks pass", conclusion="skipped"),
        lambda jobs: jobs + [dict(jobs[0], name="All required checks pass")],
        lambda jobs: _with(jobs, "Python lints / Python lints", conclusion="failure"),
        lambda _jobs_: [],
    ],
)
def test_every_test_shard_and_both_gates_must_be_green_in_the_proving_run(broken) -> None:
    gh = FakeGitHub()
    gh.add(_run(PR_RUN, "pull_request", PR_HEAD), broken(_jobs(PR_RUN, PR_HEAD)))
    assert _find(gh) is None


def test_a_run_that_never_ran_the_python_tests_proves_nothing_about_them() -> None:
    """A docs-only PR run is green without the test lane; the queue then runs it."""
    gh = FakeGitHub()
    gh.add(_run(PR_RUN, "pull_request", PR_HEAD), _jobs(PR_RUN, PR_HEAD, tests=False))
    assert _find(gh) is None


# --- CI definitions, squashes, failures ----------------------------------------------------------


@pytest.mark.parametrize(
    "changed",
    [
        [{"filename": ".github/workflows/fork-tests.yml"}],
        [{"filename": ".github/actions/setup-pm/action.yml"}],
        [{"filename": "docs/moved.yml", "previous_filename": ".github/workflows/x.yml"}],
        [{"filename": "gateway/run.py"}] * 300,
        [{"name": "gateway/run.py"}],
        ["gateway/run.py"],
        None,
    ],
)
def test_an_entry_that_changes_a_workflow_or_has_an_unreadable_diff_never_reuses_a_pr_run(changed: Any) -> None:
    gh = _pr_proof()
    gh.changed = changed
    assert _find(gh) is None


def test_an_entry_that_changes_a_workflow_still_reuses_a_queue_run_of_the_same_tree() -> None:
    """A queue run executed the same workflow files under the same event."""
    gh = _queue_proof()
    gh.changed = [{"filename": ".github/workflows/fork-tests.yml"}]
    assert _find(gh) == _url(OLD_QUEUE_RUN)


def test_a_squashed_queue_commit_has_no_pr_head_and_looks_only_at_queue_runs() -> None:
    gh = _pr_proof()
    gh.commits[QUEUE] = (TREE, [BASE])
    assert _find(gh) is None
    assert not any("event=pull_request" in call or "/compare/" in call for call in gh.calls)
    gh.add(_run(OLD_QUEUE_RUN, "merge_group", OLD_QUEUE))
    assert _find(gh) == _url(OLD_QUEUE_RUN)


@pytest.mark.parametrize("sha", ["", "main", "a" * 39, "A" * 40, "a" * 41])
def test_only_a_full_lowercase_sha_is_looked_up(sha: str) -> None:
    def boom(_path: str) -> Any:
        raise AssertionError("no lookup for a malformed SHA")

    assert reuse.find_tests_proof(REPO, sha, boom, now=NOW, log=lambda _m: None) is None


@pytest.mark.parametrize("make", [_pr_proof, _queue_proof])
def test_an_api_failure_at_any_step_runs_the_tests(make) -> None:
    gh = make()
    assert _find(gh) is not None
    steps = len(gh.calls)
    assert steps >= 4
    for failing_at in range(steps):
        gh.calls.clear()

        def flaky(path: str) -> Any:
            if len(gh.calls) == failing_at:
                gh.calls.append(path)
                raise RuntimeError("HTTP 503")
            return gh(path)

        assert reuse.find_tests_proof(REPO, QUEUE, flaky, now=NOW, log=lambda _m: None) is None


@pytest.mark.parametrize("payload", [[], {}, "nope", {"workflow_runs": "nope"}, {"sha": QUEUE, "tree": {}, "parents": []}])
def test_malformed_answers_run_the_tests(payload: Any) -> None:
    assert reuse.find_tests_proof(REPO, QUEUE, lambda _p: payload, now=NOW, log=lambda _m: None) is None


@pytest.mark.parametrize("answer", [[], "nope", None, {"id": PR_RUN}])
def test_a_malformed_run_record_runs_the_tests(answer: Any) -> None:
    gh = _pr_proof()

    def api(path: str) -> Any:
        return answer if path.endswith(f"/actions/runs/{PR_RUN}") else gh(path)

    assert reuse.find_tests_proof(REPO, QUEUE, api, now=NOW, log=lambda _m: None) is None


def test_main_writes_the_flag_the_proof_and_a_summary(tmp_path: Path) -> None:
    out, summary = tmp_path / "out", tmp_path / "summary"
    env = {"REPO": REPO, "SHA": QUEUE, "RUN_ID": str(OWN_RUN), "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(summary)}
    assert reuse.main(env, _pr_proof()) == 0
    assert out.read_text(encoding="utf-8").splitlines() == ["tests_reused=true", f"tests_proof_url={_url(PR_RUN)}"]
    assert _url(PR_RUN) in summary.read_text(encoding="utf-8")


def test_main_without_proof_writes_false_and_still_succeeds(tmp_path: Path) -> None:
    out, summary = tmp_path / "out", tmp_path / "summary"
    env = {"REPO": REPO, "SHA": QUEUE, "RUN_ID": "", "GITHUB_OUTPUT": str(out), "GITHUB_STEP_SUMMARY": str(summary)}
    assert reuse.main(env, FakeGitHub()) == 0
    assert out.read_text(encoding="utf-8").splitlines() == ["tests_reused=false"]
    assert not summary.exists()


# --- the push that follows a reusing queue run ---------------------------------------------------


def _push_after_reusing_queue_run(gh: FakeGitHub) -> str | None:
    """Main now points at QUEUE; its queue run OWN_RUN skipped the Python tests."""
    gh.add(_run(OWN_RUN, "merge_group", QUEUE), _jobs(OWN_RUN, QUEUE, tests=False))
    return fork_push_reuse.find_proof(REPO, QUEUE, gh, log=lambda _m: None)


def test_a_push_accepts_a_queue_run_that_skipped_the_tests_only_with_the_tree_proof() -> None:
    assert _push_after_reusing_queue_run(_pr_proof()) == _url(OWN_RUN)
    assert _push_after_reusing_queue_run(_queue_proof()) == _url(OWN_RUN)
    # The proving run is gone, failed on a rerun, or never existed: the push runs in full.
    assert _push_after_reusing_queue_run(FakeGitHub()) is None
    failed = FakeGitHub()
    failed.add(_run(PR_RUN, "pull_request", PR_HEAD, conclusion="failure"))
    assert _push_after_reusing_queue_run(failed) is None


# --- policy: what a reusing queue run selects ----------------------------------------------------

_LANES = {lane: "true" for lane in (
    "python", "python_prod", "frontend", "site", "scan", "deps", "uv_lock", "npm_lock", "installer",
    "bootstrap", "desktop_updater", "windows_arm64", "rust", "catalog", "docker_meta",
    "remote_backends", "mcp_catalog", "e2e", "e2e_upgrade", "e2e_desktop_core",
    "e2e_desktop_update", "ci_review", "upgrade",
)}


def test_a_reusing_queue_run_drops_the_python_tests_and_nothing_else() -> None:
    plain = ci_policy.selected_jobs(_LANES, ci_policy.FORK, "merge_group")
    reusing = ci_policy.selected_jobs(_LANES, ci_policy.FORK, "merge_group", tests_reused=True)
    assert plain["tests"] is True
    assert reusing == dict(plain, tests=False)


@pytest.mark.parametrize("event", ["pull_request", "push", "workflow_dispatch", "schedule"])
def test_the_flag_never_narrows_any_other_event(event: str) -> None:
    assert ci_policy.selected_jobs(_LANES, ci_policy.FORK, event, tests_reused=True) == ci_policy.selected_jobs(
        _LANES, ci_policy.FORK, event
    )


def test_the_flag_never_narrows_upstream() -> None:
    upstream = "NousResearch/hermes-agent"
    assert ci_policy.selected_jobs(_LANES, upstream, "merge_group", tests_reused=True) == ci_policy.selected_jobs(
        _LANES, upstream, "merge_group"
    )


def test_both_gates_pass_a_reusing_queue_run_and_still_fail_on_any_red_lane() -> None:
    selected = ci_policy.selected_jobs(_LANES, ci_policy.FORK, "merge_group", tests_reused=True)
    for gate in (selected, ci_policy.image_selected_jobs(selected)):
        needs = {name: {"result": "success" if on else "skipped"} for name, on in gate.items()}
        assert needs["tests"] == {"result": "skipped"}
        assert not ci_policy.evaluate_needs(needs, gate).failed
        # The tests ran anyway and failed, or another lane is red: the gate is red.
        assert ci_policy.evaluate_needs(dict(needs, tests={"result": "failure"}), gate).failed == ["tests"]
        assert ci_policy.evaluate_needs(dict(needs, lint={"result": "failure"}), gate).failed == ["lint"]
        assert ci_policy.evaluate_needs(dict(needs, **{"js-tests": {"result": "skipped"}}), gate).failed == ["js-tests"]


def test_without_the_flag_a_queue_run_that_skips_the_tests_fails_the_gate() -> None:
    selected = ci_policy.selected_jobs(_LANES, ci_policy.FORK, "merge_group")
    needs = {name: {"result": "success" if on else "skipped"} for name, on in selected.items()}
    assert ci_policy.evaluate_needs(dict(needs, tests={"result": "skipped"}), selected).failed == ["tests"]


def test_the_select_step_only_trusts_the_exact_string_true(monkeypatch, capsys) -> None:
    monkeypatch.setenv("LANES", json.dumps(_LANES))
    monkeypatch.setenv("REPO", ci_policy.FORK)
    monkeypatch.setenv("EVENT_NAME", "merge_group")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("REUSED", raising=False)
    monkeypatch.setattr(sys, "argv", ["ci_policy.py", "--select"])
    for value, skipped in (("true", True), ("True", False), ("1", False), ("false", False), ("", False)):
        monkeypatch.setenv("TESTS_REUSED", value)
        ci_policy.main()
        selected = json.loads(capsys.readouterr().out.strip().removeprefix("selected_jobs="))
        assert selected["tests"] is not skipped


# --- workflow wiring -----------------------------------------------------------------------------


def test_the_detect_job_looks_for_the_proof_in_the_fork_queue_only_and_feeds_the_selector() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/fork-ci.yml").read_text(encoding="utf-8"))
    steps = workflow["jobs"]["detect"]["steps"]
    by_id = {step.get("id"): (index, step) for index, step in enumerate(steps)}
    reuse_index, reuse_step = by_id["queue-reuse"]
    select_index, select_step = by_id["select-jobs"]
    assert reuse_index < select_index
    assert reuse_step["if"] == "github.event_name == 'merge_group' && github.repository == 'switchroom/hermes-agent'"
    assert reuse_step["run"] == "python3 scripts/ci/fork_queue_reuse.py"
    assert reuse_step["env"]["SHA"] == "${{ github.sha }}"
    assert reuse_step["env"]["RUN_ID"] == "${{ github.run_id }}"
    assert select_step["env"]["TESTS_REUSED"] == "${{ steps.queue-reuse.outputs.tests_reused }}"
    # The lookup reads runs, jobs and commits with the workflow's own read-only token.
    assert workflow["permissions"]["actions"] == "read" and workflow["permissions"]["contents"] == "read"
    # The lane the flag turns off is the one the test job is gated on.
    assert workflow["jobs"]["tests"]["if"] == "${{ fromJSON(needs.detect.outputs.selected_jobs).tests }}"


def test_the_shard_pattern_matches_the_names_the_test_lane_reports() -> None:
    workflow = yaml.safe_load((ROOT / ".github/workflows/fork-ci.yml").read_text(encoding="utf-8"))
    lane = yaml.safe_load((ROOT / ".github/workflows/fork-tests.yml").read_text(encoding="utf-8"))
    name = f"{workflow['jobs']['tests']['name']} / {lane['jobs']['test']['name']} (3, 16)"
    assert reuse.TEST_SHARD_RE.match(name)
    assert fork_push_reuse.TESTS_LANE_PREFIX == f"{workflow['jobs']['tests']['name']} / {lane['jobs']['test']['name']}"
