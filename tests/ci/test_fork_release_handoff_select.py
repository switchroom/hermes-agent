"""Fork-only: Release Handoff picks the image to pin, and catch-up re-runs a handoff that gave up."""

from __future__ import annotations

import base64
import json
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.ci import fork_release_handoff_select as sel

REPO = "switchroom/hermes-agent"
FLEET = "switchroom/switchroom"
PINNED = "1" * 40
NEW = "2" * 40
NEWER = "3" * 40
OWN_RUN = "900"


def image_run(run_id: int, sha: str, **over: Any) -> dict[str, Any]:
    row = {
        "id": run_id,
        "head_sha": sha,
        "head_branch": "main",
        "event": "push",
        "status": "completed",
        "conclusion": "success",
        "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}",
        "head_repository": {"full_name": REPO},
    }
    row.update(over)
    return row


class FakeGitHub:
    """Answers the REST reads the selector makes; records every path it was asked for."""

    def __init__(self) -> None:
        self.handoff_runs: list[dict[str, Any]] = [{"id": int(OWN_RUN), "status": "in_progress"}]
        self.pulls: list[dict[str, Any]] = []
        self.pinned = PINNED
        self.image_runs: list[dict[str, Any]] = []
        self.manifests: set[int] = set()
        self.ancestry: dict[tuple[str, str], str] = {}
        self.fail: dict[str, Exception] = {}
        self.calls: list[str] = []
        self.run_jobs: dict[int, list[dict[str, Any]]] = {}
        self.pin_revisions: dict[str, str] = {}  # pin PR head sha -> the Agent revision it pins
        self.queued: set[int] = set()
        self.armed: dict[int, str] = {}  # pin number -> merge state, for pins armed for auto-merge
        self.graphql_calls: list[str] = []

    def graphql(self, query: str) -> Any:
        self.graphql_calls.append(query)
        number = int(query.split("pullRequest(number:", 1)[1].split(")", 1)[0])
        assert 'repository(owner:"switchroom",name:"switchroom")' in query
        assert "isInMergeQueue mergeStateStatus autoMergeRequest{enabledAt}" in query
        armed = number in self.armed
        return {"data": {"repository": {"pullRequest": {
            "isInMergeQueue": number in self.queued,
            "mergeStateStatus": self.armed.get(number, "BLOCKED"),
            "autoMergeRequest": {"enabledAt": "then"} if armed else None,
        }}}}

    def __call__(self, path: str) -> Any:
        self.calls.append(path)
        for prefix, exc in self.fail.items():
            if path.startswith(prefix):
                raise exc
        if path.startswith(f"repos/{REPO}/actions/workflows/release-handoff.yml/runs"):
            return {"workflow_runs": self.handoff_runs}
        if path.startswith(f"repos/{FLEET}/pulls?"):
            return self.pulls
        if path.startswith(f"repos/{FLEET}/contents/release/agent-image-manifest.json"):
            ref = path.split("?ref=", 1)[1]
            body = json.dumps({"schema_version": 1, "revision": self.pinned if ref == "main" else self.pin_revisions[ref]}).encode()
            return {"encoding": "base64", "content": base64.encodebytes(body).decode()}
        if path.startswith(f"repos/{REPO}/actions/workflows/fork-agent-image.yml/runs"):
            assert "branch=main" in path and "status=success" in path
            return {"workflow_runs": self.image_runs}
        if path.startswith(f"repos/{REPO}/actions/runs/") and "/jobs?" in path:
            run_id = int(path.split("/runs/", 1)[1].split("/", 1)[0])
            return {"jobs": self.run_jobs.get(run_id, [])}
        if path.startswith(f"repos/{REPO}/actions/runs/") and "/artifacts" in path:
            run_id = int(path.split("/runs/", 1)[1].split("/", 1)[0])
            sha = next((r["head_sha"] for r in self.image_runs if r["id"] == run_id), NEW)
            artifacts = [{"name": f"agent-image-manifest-{sha}", "expired": False}] if run_id in self.manifests else []
            return {"artifacts": [{"name": f"fork-agent-image-publication-evidence-{sha}", "expired": False}, *artifacts]}
        if path.startswith(f"repos/{REPO}/compare/"):
            base, head = path.split("/compare/", 1)[1].split("?", 1)[0].split("...")
            return {"status": self.ancestry.get((base, head), "ahead")}
        raise AssertionError(f"unexpected read {path}")


OPEN_PIN_HEAD = "9" * 40


def pin_pr(number: int = 663, revision: str = PINNED, head_sha: str = OPEN_PIN_HEAD, repo: str = FLEET) -> dict[str, Any]:
    return {"number": number, "head": {"ref": f"release/pin-agent-{revision[:8]}", "sha": head_sha,
                                       "repo": {"full_name": repo}}}


def select(env: dict[str, str], gh: FakeGitHub) -> dict[str, str]:
    return sel.select(env, gh, gh.graphql)


def catch_up_env(**over: str) -> dict[str, str]:
    env = {"GITHUB_REPOSITORY": REPO, "GITHUB_RUN_ID": OWN_RUN, "EVENT_NAME": "schedule", "FLEET_REPO": FLEET}
    env.update(over)
    return env


@pytest.fixture
def gh() -> FakeGitHub:
    return FakeGitHub()


def test_catch_up_pins_the_newest_published_image_once_the_blocking_pin_merged(gh: FakeGitHub) -> None:
    # 20 Dec 2026: the handoff for NEW gave up while an older pin was open; that pin has merged since.
    gh.image_runs = [image_run(12, NEW)]
    gh.manifests = {12}
    assert select(catch_up_env(), gh) == {
        "found": "true", "run-id": "12", "sha": NEW, "run-url": f"https://github.com/{REPO}/actions/runs/12",
    }


def test_catch_up_skips_runs_that_published_nothing_and_never_a_failed_image(gh: FakeGitHub) -> None:
    gh.image_runs = [
        image_run(14, NEWER, conclusion="failure"),   # the list is filtered by success; never trust it alone
        image_run(13, NEWER),                         # docs-only push: green, no manifest
        image_run(12, NEW, event="pull_request"),     # pull requests never publish
        image_run(11, NEW),
    ]
    gh.manifests = {11, 12, 14}
    assert select(catch_up_env(), gh)["run-id"] == "11"


@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch"])
def test_catch_up_hands_off_a_newer_image_past_an_older_open_pin_it_contains(gh: FakeGitHub, event: str) -> None:
    # 21 Dec 2026: #684 (older Agent) sat open while a newer image waited; the opener now supersedes it.
    gh.pulls = [{"number": 5, "head": {"ref": "feature/x", "sha": "8" * 40, "repo": {"full_name": FLEET}}},
                pin_pr(684, NEW)]
    gh.pin_revisions = {OPEN_PIN_HEAD: NEW}
    gh.image_runs, gh.manifests = [image_run(13, NEWER)], {13}
    assert select(catch_up_env(EVENT_NAME=event), gh)["sha"] == NEWER
    # The ancestry proof is the compare API on the fork, the open pin's revision first.
    assert f"repos/{REPO}/compare/{NEW}...{NEWER}?per_page=1" in gh.calls
    assert len(gh.graphql_calls) == 1


def test_catch_up_never_hands_off_past_a_pin_in_the_merge_queue(gh: FakeGitHub) -> None:
    gh.pulls, gh.pin_revisions, gh.queued = [pin_pr(684, NEW)], {OPEN_PIN_HEAD: NEW}, {684}
    gh.image_runs, gh.manifests = [image_run(13, NEWER)], {13}
    assert select(catch_up_env(), gh) == {"found": "false"}
    assert not any("/compare/" in path and path.startswith(f"repos/{REPO}/compare/{NEW}") for path in gh.calls)


@pytest.mark.parametrize("state,blocks", [("CLEAN", True), ("UNSTABLE", True), ("UNKNOWN", True),
                                          ("BLOCKED", False), ("DIRTY", False)])
def test_catch_up_waits_for_an_armed_green_pin_but_not_a_running_or_failed_one(
        gh: FakeGitHub, state: str, blocks: bool) -> None:
    # The opener supersedes an armed pin only while its checks run or failed (or it conflicts).
    gh.pulls, gh.pin_revisions, gh.armed = [pin_pr(684, NEW)], {OPEN_PIN_HEAD: NEW}, {684: state}
    gh.image_runs, gh.manifests = [image_run(13, NEWER)], {13}
    assert select(catch_up_env(), gh)["found"] == ("false" if blocks else "true")


@pytest.mark.parametrize("status", ["identical", "behind"])
def test_catch_up_leaves_an_open_pin_that_already_carries_the_image(gh: FakeGitHub, status: str) -> None:
    gh.pulls, gh.pin_revisions = [pin_pr(687, NEWER)], {OPEN_PIN_HEAD: NEWER}
    gh.image_runs, gh.manifests = [image_run(12, NEW)], {12}
    gh.ancestry[(NEWER, NEW)] = status
    assert select(catch_up_env(), gh) == {"found": "false"}


def test_catch_up_refuses_an_open_pin_with_unrelated_history(gh: FakeGitHub) -> None:
    gh.pulls, gh.pin_revisions = [pin_pr(687, NEWER)], {OPEN_PIN_HEAD: NEWER}
    gh.image_runs, gh.manifests = [image_run(12, NEW)], {12}
    gh.ancestry[(NEWER, NEW)] = "diverged"
    with pytest.raises(ValueError, match="not an ancestor"):
        select(catch_up_env(), gh)
    assert sel.main(catch_up_env(), gh, gh.graphql) == 1


def test_an_unreadable_queue_state_fails_the_run(gh: FakeGitHub) -> None:
    gh.pulls, gh.pin_revisions = [pin_pr(684, NEW)], {OPEN_PIN_HEAD: NEW}
    gh.image_runs, gh.manifests = [image_run(13, NEWER)], {13}
    assert sel.main(catch_up_env(), gh, lambda _query: {"data": None}) == 1


def test_a_pin_branch_from_a_fork_of_the_fleet_repo_does_not_block(gh: FakeGitHub) -> None:
    gh.pulls = [pin_pr(7, NEWER, repo="someone/switchroom")]
    gh.image_runs, gh.manifests = [image_run(12, NEW)], {12}
    assert select(catch_up_env(), gh)["found"] == "true"


@pytest.mark.parametrize("jobs", [
    [],  # queued: no job yet
    [{"name": "Choose the Agent image to pin", "status": "in_progress"}],
    [{"name": "Choose the Agent image to pin", "status": "completed"},
     {"name": "Pin Agent in hermes-fleet", "status": "queued"}],  # waiting for the writer group
    [{"name": "Choose the Agent image to pin", "status": "completed"},
     {"name": "Something renamed", "status": "completed"}],  # no finished pin job listed: active
])
def test_catch_up_does_nothing_while_another_handoff_chooses_or_pins(gh: FakeGitHub, jobs: list) -> None:
    gh.handoff_runs.append({"id": 899, "status": "in_progress"})
    gh.run_jobs[899] = jobs
    gh.image_runs, gh.manifests = [image_run(12, NEW)], {12}
    assert select(catch_up_env(), gh) == {"found": "false"}
    assert not any("/pulls?" in path for path in gh.calls)


def test_a_handoff_that_only_watches_its_pin_merge_does_not_block_catch_up(gh: FakeGitHub) -> None:
    gh.handoff_runs.append({"id": 899, "status": "in_progress"})
    gh.run_jobs[899] = [{"name": "Choose the Agent image to pin", "status": "completed"},
                        {"name": "Pin Agent in hermes-fleet", "status": "completed"},
                        {"name": "Wait for the Agent pin to merge", "status": "in_progress"}]
    gh.image_runs, gh.manifests = [image_run(12, NEW)], {12}
    assert select(catch_up_env(), gh)["found"] == "true"


def test_finished_handoffs_do_not_count_as_active(gh: FakeGitHub) -> None:
    gh.handoff_runs.append({"id": 899, "status": "completed"})
    gh.image_runs, gh.manifests = [image_run(12, NEW)], {12}
    assert select(catch_up_env(), gh)["found"] == "true"


def test_catch_up_does_nothing_when_fleet_already_pins_the_newest_published_image(gh: FakeGitHub) -> None:
    gh.image_runs = [image_run(13, NEWER), image_run(12, PINNED), image_run(11, NEW)]
    gh.manifests = {11, 12}
    assert select(catch_up_env(), gh) == {"found": "false"}
    # Runs older than the pinned revision's are not even inspected.
    assert not any("/runs/11/" in path for path in gh.calls)


@pytest.mark.parametrize("status", ["behind", "identical"])
def test_catch_up_never_downgrades_fleet(gh: FakeGitHub, status: str) -> None:
    gh.image_runs, gh.manifests = [image_run(12, NEW)], {12}
    gh.ancestry[(PINNED, NEW)] = status
    assert select(catch_up_env(), gh) == {"found": "false"}


def test_a_pin_that_diverged_from_fork_main_fails_the_run_so_the_stall_stays_visible(gh: FakeGitHub) -> None:
    gh.image_runs, gh.manifests = [image_run(12, NEW)], {12}
    gh.ancestry[(PINNED, NEW)] = "diverged"
    with pytest.raises(ValueError, match="does not descend"):
        select(catch_up_env(), gh)
    assert sel.main(catch_up_env(), gh, gh.graphql) == 1


def test_an_unreadable_fleet_pin_fails_the_run(gh: FakeGitHub) -> None:
    gh.pinned = "not-a-sha"
    gh.image_runs, gh.manifests = [image_run(12, NEW)], {12}
    assert sel.main(catch_up_env(), gh, gh.graphql) == 1


def test_workflow_run_pins_the_triggering_run_only(gh: FakeGitHub) -> None:
    env = catch_up_env(EVENT_NAME="workflow_run", SOURCE_RUN_ID="12", SOURCE_SHA=NEW,
                       SOURCE_RUN_URL="https://example.invalid/run/12")
    gh.image_runs, gh.manifests = [image_run(12, NEW)], {12}
    # An open pin does not stop it here: the opener supersedes, waits for or re-arms that pin.
    gh.pulls = [pin_pr(663, PINNED)]
    assert select(env, gh) == {"found": "true", "run-id": "12", "sha": NEW, "run-url": "https://example.invalid/run/12"}
    assert all("/runs/12/artifacts" in path for path in gh.calls)
    assert gh.graphql_calls == []


def test_workflow_run_without_a_manifest_pins_nothing_and_succeeds(gh: FakeGitHub, tmp_path: Path) -> None:
    out = tmp_path / "out"
    env = catch_up_env(EVENT_NAME="workflow_run", SOURCE_RUN_ID="12", SOURCE_SHA=NEW, GITHUB_OUTPUT=str(out))
    gh.image_runs = [image_run(12, NEW)]
    assert sel.main(env, gh, gh.graphql) == 0
    assert out.read_text() == "found=false\n"


@pytest.mark.parametrize("run_id,sha", [("", NEW), ("12", ""), ("12; rm -rf /", NEW), ("12", "ABCDEF0123" * 4)])
def test_workflow_run_rejects_a_malformed_source(gh: FakeGitHub, run_id: str, sha: str) -> None:
    env = catch_up_env(EVENT_NAME="workflow_run", SOURCE_RUN_ID=run_id, SOURCE_SHA=sha)
    assert sel.main(env, gh, gh.graphql) == 1
    assert gh.calls == []


def test_outputs_are_written_for_the_pin_job(gh: FakeGitHub, tmp_path: Path) -> None:
    out = tmp_path / "out"
    gh.image_runs, gh.manifests = [image_run(12, NEW)], {12}
    assert sel.main(catch_up_env(GITHUB_OUTPUT=str(out)), gh, gh.graphql) == 0
    assert out.read_text().splitlines() == [
        "found=true", "run-id=12", f"sha={NEW}", f"run-url=https://github.com/{REPO}/actions/runs/12",
    ]


def test_reads_retry_a_transient_github_error(monkeypatch: pytest.MonkeyPatch) -> None:
    answers = [(1, "", "gh: Service Unavailable (HTTP 503)"), (0, '{"ok": true}', "")]
    calls: list[list[str]] = []

    class Done:
        def __init__(self, code: int, out: str, err: str) -> None:
            self.returncode, self.stdout, self.stderr = code, out, err

    def fake_run(args: list[str], **_: Any) -> Done:
        calls.append(args)
        return Done(*answers.pop(0))

    monkeypatch.setattr(sel.subprocess, "run", fake_run)
    monkeypatch.setattr(sel.time, "sleep", lambda _s: None)
    assert sel.gh_api("repos/x/y") == {"ok": True}
    assert len(calls) == 2


def test_reads_do_not_retry_a_permanent_github_error(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    class Done:
        returncode, stdout, stderr = 1, "", "gh: Not Found (HTTP 404)"

    monkeypatch.setattr(sel.subprocess, "run", lambda args, **_: calls.append(args) or Done())
    with pytest.raises(RuntimeError, match="404"):
        sel.gh_api("repos/x/y")
    assert len(calls) == 1
