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
            body = json.dumps({"schema_version": 1, "revision": self.pinned}).encode()
            return {"encoding": "base64", "content": base64.encodebytes(body).decode()}
        if path.startswith(f"repos/{REPO}/actions/workflows/fork-agent-image.yml/runs"):
            assert "branch=main" in path and "status=success" in path
            return {"workflow_runs": self.image_runs}
        if path.startswith(f"repos/{REPO}/actions/runs/") and "/artifacts" in path:
            run_id = int(path.split("/runs/", 1)[1].split("/", 1)[0])
            sha = next((r["head_sha"] for r in self.image_runs if r["id"] == run_id), NEW)
            artifacts = [{"name": f"agent-image-manifest-{sha}", "expired": False}] if run_id in self.manifests else []
            return {"artifacts": [{"name": f"fork-agent-image-publication-evidence-{sha}", "expired": False}, *artifacts]}
        if path.startswith(f"repos/{REPO}/compare/"):
            base, head = path.split("/compare/", 1)[1].split("?", 1)[0].split("...")
            return {"status": self.ancestry.get((base, head), "ahead")}
        raise AssertionError(f"unexpected read {path}")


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
    assert sel.select(catch_up_env(), gh) == {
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
    assert sel.select(catch_up_env(), gh)["run-id"] == "11"


@pytest.mark.parametrize("event", ["schedule", "workflow_dispatch"])
def test_catch_up_does_nothing_while_a_pin_pr_is_open(gh: FakeGitHub, event: str) -> None:
    gh.pulls = [
        {"number": 5, "head": {"ref": "feature/x", "repo": {"full_name": FLEET}}},
        {"number": 663, "head": {"ref": "release/pin-agent-0123abcd", "repo": {"full_name": FLEET}}},
    ]
    gh.image_runs, gh.manifests = [image_run(12, NEW)], {12}
    assert sel.select(catch_up_env(EVENT_NAME=event), gh) == {"found": "false"}
    assert not any("fork-agent-image.yml" in path for path in gh.calls)


def test_a_pin_branch_from_a_fork_of_the_fleet_repo_does_not_block(gh: FakeGitHub) -> None:
    gh.pulls = [{"number": 7, "head": {"ref": "release/pin-agent-0123abcd", "repo": {"full_name": "someone/switchroom"}}}]
    gh.image_runs, gh.manifests = [image_run(12, NEW)], {12}
    assert sel.select(catch_up_env(), gh)["found"] == "true"


def test_catch_up_does_nothing_while_another_handoff_is_queued_or_running(gh: FakeGitHub) -> None:
    gh.handoff_runs.append({"id": 899, "status": "queued"})
    gh.image_runs, gh.manifests = [image_run(12, NEW)], {12}
    assert sel.select(catch_up_env(), gh) == {"found": "false"}
    assert not any("/pulls?" in path for path in gh.calls)


def test_finished_handoffs_do_not_count_as_active(gh: FakeGitHub) -> None:
    gh.handoff_runs.append({"id": 899, "status": "completed"})
    gh.image_runs, gh.manifests = [image_run(12, NEW)], {12}
    assert sel.select(catch_up_env(), gh)["found"] == "true"


def test_catch_up_does_nothing_when_fleet_already_pins_the_newest_published_image(gh: FakeGitHub) -> None:
    gh.image_runs = [image_run(13, NEWER), image_run(12, PINNED), image_run(11, NEW)]
    gh.manifests = {11, 12}
    assert sel.select(catch_up_env(), gh) == {"found": "false"}
    # Runs older than the pinned revision's are not even inspected.
    assert not any("/runs/11/" in path for path in gh.calls)


@pytest.mark.parametrize("status", ["behind", "identical"])
def test_catch_up_never_downgrades_fleet(gh: FakeGitHub, status: str) -> None:
    gh.image_runs, gh.manifests = [image_run(12, NEW)], {12}
    gh.ancestry[(PINNED, NEW)] = status
    assert sel.select(catch_up_env(), gh) == {"found": "false"}


def test_a_pin_that_diverged_from_fork_main_fails_the_run_so_the_stall_stays_visible(gh: FakeGitHub) -> None:
    gh.image_runs, gh.manifests = [image_run(12, NEW)], {12}
    gh.ancestry[(PINNED, NEW)] = "diverged"
    with pytest.raises(ValueError, match="does not descend"):
        sel.select(catch_up_env(), gh)
    assert sel.main(catch_up_env(), gh) == 1


def test_an_unreadable_fleet_pin_fails_the_run(gh: FakeGitHub) -> None:
    gh.pinned = "not-a-sha"
    gh.image_runs, gh.manifests = [image_run(12, NEW)], {12}
    assert sel.main(catch_up_env(), gh) == 1


def test_workflow_run_pins_the_triggering_run_only(gh: FakeGitHub) -> None:
    env = catch_up_env(EVENT_NAME="workflow_run", SOURCE_RUN_ID="12", SOURCE_SHA=NEW,
                       SOURCE_RUN_URL="https://example.invalid/run/12")
    gh.image_runs, gh.manifests = [image_run(12, NEW)], {12}
    # An open pin does not stop it here: the opener waits for that pin, re-arms or supersedes it.
    gh.pulls = [{"number": 663, "head": {"ref": "release/pin-agent-0123abcd", "repo": {"full_name": FLEET}}}]
    assert sel.select(env, gh) == {"found": "true", "run-id": "12", "sha": NEW, "run-url": "https://example.invalid/run/12"}
    assert all("/runs/12/artifacts" in path for path in gh.calls)


def test_workflow_run_without_a_manifest_pins_nothing_and_succeeds(gh: FakeGitHub, tmp_path: Path) -> None:
    out = tmp_path / "out"
    env = catch_up_env(EVENT_NAME="workflow_run", SOURCE_RUN_ID="12", SOURCE_SHA=NEW, GITHUB_OUTPUT=str(out))
    gh.image_runs = [image_run(12, NEW)]
    assert sel.main(env, gh) == 0
    assert out.read_text() == "found=false\n"


@pytest.mark.parametrize("run_id,sha", [("", NEW), ("12", ""), ("12; rm -rf /", NEW), ("12", "ABCDEF0123" * 4)])
def test_workflow_run_rejects_a_malformed_source(gh: FakeGitHub, run_id: str, sha: str) -> None:
    env = catch_up_env(EVENT_NAME="workflow_run", SOURCE_RUN_ID=run_id, SOURCE_SHA=sha)
    assert sel.main(env, gh) == 1
    assert gh.calls == []


def test_outputs_are_written_for_the_pin_job(gh: FakeGitHub, tmp_path: Path) -> None:
    out = tmp_path / "out"
    gh.image_runs, gh.manifests = [image_run(12, NEW)], {12}
    assert sel.main(catch_up_env(GITHUB_OUTPUT=str(out)), gh) == 0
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
