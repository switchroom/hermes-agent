"""Fork-only: a rebuilt merge-queue entry cancels its own stale ``Fork CI`` run, and nothing else."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.ci import ci_policy, fork_queue_supersede as sup

REPO = "switchroom/hermes-agent"
OWN_ID = 500
OWN_SHA = "a" * 40
OWN_REF = f"refs/heads/gh-readonly-queue/main/pr-454-{'f' * 40}"


def _run(rid: int, **over: Any) -> dict[str, Any]:
    run = {
        "id": rid,
        "event": "merge_group",
        "path": ".github/workflows/fork-ci.yml",
        "status": "in_progress",
        "head_sha": "b" * 40,
        "head_branch": f"gh-readonly-queue/main/pr-454-{'c' * 40}",
        "html_url": f"https://github.com/{REPO}/actions/runs/{rid}",
    }
    run.update(over)
    return run


def _env(**over: str) -> dict[str, str]:
    env = {
        "REPO": REPO, "RUN_ID": str(OWN_ID), "HEAD_REF": OWN_REF, "HEAD_SHA": OWN_SHA,
        "GITHUB_WORKFLOW_REF": f"{REPO}/.github/workflows/fork-ci.yml@{OWN_REF}",
    }
    env.update(over)
    return env


class FakeApi:
    def __init__(self, runs: list[dict[str, Any]], fail_cancel: set[int] = frozenset(), fail_list: bool = False):
        self.runs, self.fail_cancel, self.fail_list = runs, fail_cancel, fail_list
        self.cancelled: list[int] = []

    def __call__(self, path: str, method: str) -> Any:
        if method == "GET":
            assert path.startswith(f"repos/{REPO}/actions/workflows/fork-ci.yml/runs?event=merge_group&status=")
            if self.fail_list:
                raise RuntimeError("HTTP 502")
            status = path.split("status=", 1)[1].split("&", 1)[0]
            return {"workflow_runs": [r for r in self.runs if r["status"] == status]}
        assert method == "POST" and path.endswith("/cancel"), (method, path)
        rid = int(path.split("/runs/", 1)[1].split("/", 1)[0])
        if rid in self.fail_cancel:
            raise RuntimeError("HTTP 409: Cannot cancel a workflow run that is completed.")
        self.cancelled.append(rid)
        return None


def _main(api: FakeApi, **env: str) -> list[str]:
    logs: list[str] = []
    assert sup.main(_env(**env), api, logs.append) == 0
    return logs


@pytest.mark.parametrize(
    ("ref", "expected"),
    [
        ("refs/heads/gh-readonly-queue/main/pr-454-" + "0" * 40, ("main", 454)),
        ("gh-readonly-queue/release/v1/pr-7-" + "9" * 40, ("release/v1", 7)),
        ("refs/heads/main", None),
        ("refs/pull/454/merge", None),
        ("gh-readonly-queue/main/pr-454-short", None),
        ("", None),
    ],
)
def test_queue_branch_names_its_base_and_pr(ref: str, expected: tuple[str, int] | None) -> None:
    assert sup.queue_entry(ref) == expected


def test_rebuilt_entry_cancels_every_older_unfinished_run_of_its_own_pr() -> None:
    api = FakeApi([
        _run(401, status="queued"),
        _run(402),
        _run(403, status="waiting"),
    ])
    logs = _main(api)
    assert api.cancelled == [401, 402, 403]
    assert sum("Cancelled superseded queue run" in line for line in logs) == 3


@pytest.mark.parametrize(
    "run",
    [
        _run(OWN_ID),  # this run
        _run(OWN_ID + 1),  # a newer run: only ever cancelled by itself, never by an older one
        _run(401, head_branch=f"gh-readonly-queue/main/pr-455-{'c' * 40}"),  # another PR's entry
        _run(401, head_branch=f"gh-readonly-queue/release/pr-454-{'c' * 40}"),  # another base
        _run(401, head_branch="main", event="push"),  # push to main
        _run(401, event="schedule", head_branch="main"),  # nightly
        _run(401, event="workflow_dispatch", head_branch="main"),  # release / manual dispatch
        _run(401, event="pull_request", head_branch="feature"),
        _run(401, path=".github/workflows/docker.yml"),
        _run(401, head_sha=OWN_SHA),  # same commit: never leave a cancelled gate on it
        _run(401, status="completed", conclusion="success"),
    ],
)
def test_runs_that_are_not_this_entrys_stale_run_are_never_cancelled(run: dict[str, Any]) -> None:
    assert sup.superseded([run], run_id=OWN_ID, head_ref=OWN_REF, head_sha=OWN_SHA) == []


def test_a_run_that_is_not_a_queue_run_makes_no_api_call() -> None:
    def boom(path: str, method: str) -> Any:
        raise AssertionError(f"no API call expected: {method} {path}")

    logs: list[str] = []
    assert sup.main(_env(HEAD_REF="refs/heads/main"), boom, logs.append) == 0
    assert sup.main(_env(HEAD_REF=""), boom, logs.append) == 0
    assert sup.main(_env(RUN_ID="x"), boom, logs.append) == 0


def test_api_errors_only_warn_and_never_fail_the_run() -> None:
    assert "could not list" in "".join(_main(FakeApi([_run(401)], fail_list=True)))
    api = FakeApi([_run(401), _run(402)], fail_cancel={401})
    logs = _main(api)
    assert api.cancelled == [402]
    assert any(line.startswith("::warning::") and "401" in line for line in logs)


def test_detect_runs_it_first_for_queue_runs_with_cancel_rights() -> None:
    ci = yaml.safe_load((ROOT / ".github/workflows/fork-ci.yml").read_text(encoding="utf-8"))
    detect = ci["jobs"]["detect"]
    # The job keeps every workflow-level permission and adds only actions: write.
    assert detect["permissions"] == {**ci["permissions"], "actions": "write"}
    names = [step.get("name") for step in detect["steps"]]
    step = detect["steps"][names.index("Cancel this PR's superseded merge-queue runs")]
    # Before classification, so the stale run's runners free up as early as possible.
    assert names.index(step["name"]) < [s.get("id") for s in detect["steps"]].index("classify")
    assert step["if"] == "github.event_name == 'merge_group' && github.repository == 'switchroom/hermes-agent'"
    assert step["continue-on-error"] is True
    assert step["run"] == "python3 scripts/ci/fork_queue_supersede.py"
    assert step["env"]["HEAD_REF"] == "${{ github.event.merge_group.head_ref }}"
    assert step["env"]["RUN_ID"] == "${{ github.run_id }}"


def test_a_cancelled_stale_run_cannot_pass_the_required_gate() -> None:
    selected = ci_policy.selected_jobs({"python": "true", "frontend": "true"}, REPO, "merge_group")
    for cancelled in [name for name, on in selected.items() if on]:
        needs = {name: {"result": "success" if on else "skipped"} for name, on in selected.items()}
        needs[cancelled] = {"result": "cancelled"}
        assert ci_policy.evaluate_needs(needs, selected).failed == [cancelled]


def test_the_linear_lanes_workflow_cancels_only_its_own_stale_runs() -> None:
    lanes = ".github/workflows/fork-linear-lanes.yml"
    runs = [_run(401, path=lanes), _run(402)]  # 402 is a Fork CI run of the same entry
    listed: list[str] = []
    cancelled: list[int] = []

    def api(path: str, method: str) -> Any:
        if method == "GET":
            listed.append(path)
            status = path.split("status=", 1)[1].split("&", 1)[0]
            return {"workflow_runs": [r for r in runs if r["status"] == status]}
        cancelled.append(int(path.split("/runs/", 1)[1].split("/", 1)[0]))
        return None

    env = _env(GITHUB_WORKFLOW_REF=f"{REPO}/.github/workflows/fork-linear-lanes.yml@{OWN_REF}")
    assert sup.main(env, api, lambda _line: None) == 0
    assert cancelled == [401]
    assert listed and all(p.startswith(f"repos/{REPO}/actions/workflows/fork-linear-lanes.yml/runs?") for p in listed)


@pytest.mark.parametrize(
    "workflow_ref",
    [
        f"{REPO}/.github/workflows/docker.yml@{OWN_REF}",  # the step copied into another workflow
        "",  # not running on Actions
        "fork-linear-lanes.yml",  # not a workflow ref
    ],
)
def test_a_step_outside_the_served_workflows_cancels_nothing(workflow_ref: str) -> None:
    def boom(path: str, method: str) -> Any:
        raise AssertionError(f"no API call expected: {method} {path}")

    logs: list[str] = []
    # An explicit WORKFLOW input is ignored: only the runner's own workflow ref counts.
    env = _env(GITHUB_WORKFLOW_REF=workflow_ref, WORKFLOW="fork-ci.yml")
    assert sup.main(env, boom, logs.append) == 0
    assert logs and logs[0].startswith("::warning::")
