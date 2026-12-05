"""Commit statuses cannot prove the producer of an app-pinned requirement.

Exercise the native completion boundary with real SQLite and synthetic GitHub
responses. A matching creator name, URL or isRequired flag is not app attribution.
"""
from __future__ import annotations

import json

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_pr_acceptance as acceptance
from hermes_cli.kanban_db_connect import connect


@pytest.fixture
def status_api(monkeypatch):
    head = "a" * 40
    # runs=None: the login is refused the Checks API (fine-grained token), so jobs are read.
    state = {"head": head, "status_state": "success", "jobs": [], "app_id": 17, "runs": None}

    def api(endpoint, *, query=None, paginate=False, profile_home=None):
        if endpoint == "graphql":
            return {"data": {"repository": {"pullRequest": {
                "headRefOid": head, "baseRefName": "main", "state": "MERGED",
                "baseRef": {"branchProtectionRule": {"requiredStatusChecks": [
                    {"context": "required", "app": {"databaseId": state["app_id"]}},
                ]}},
            }}}}
        if "/rules/branches/" in endpoint:
            return [[]]
        if "/check-runs" in endpoint:
            if state["runs"] is None:
                raise acceptance._GateAuthError("HTTP 403 on check-runs", status="403")
            return [{"total_count": len(state["runs"]), "check_runs": state["runs"]}]
        if "/actions/runs?" in endpoint:
            return [{"total_count": 1, "workflow_runs": [{"id": 5, "head_sha": head}]}]
        if endpoint.startswith("repos/acme/repo/actions/runs/5/jobs?"):
            return [{"total_count": len(state["jobs"]), "jobs": state["jobs"]}]
        if "/statuses" in endpoint:
            return [[{
                "id": 42, "context": "required", "state": state["status_state"],
                "creator": {"login": "trusted-app[bot]", "type": "Bot", "id": 1700},
                "target_url": "https://github.com/acme/repo/actions/runs/42",
                "isRequired": True,
            }]]
        if "/pulls/" in endpoint:
            return {"head": {"sha": state["head"]}, "base": {"ref": "main"},
                    "state": "closed", "merged": True}
        raise AssertionError(f"Unexpected GitHub endpoint: {endpoint}")

    monkeypatch.setattr(acceptance, "_api", api)
    return state


@pytest.mark.parametrize("status_state", ["success", "pending", "failure", "error"])
def test_pinned_status_retains_evidence_without_claiming_app_attribution(status_api, status_state):
    status_api["status_state"] = status_state
    kb.init_db()
    with connect() as conn:
        tid = kb.create_task(conn, title="Publish", completion_contract="acme/repo")
        owner = kb.claim_task(conn, tid)
        assert owner is not None
        assert not kb.complete_task(
            conn, tid, result="merged", expected_run_id=owner.current_run_id,
            metadata={"published_pr": "https://github.com/acme/repo/pull/7"},
        )
        task = kb.get_task(conn, tid)
        assert task is not None
        assert task.status == "running"
        assert task.current_run_id == owner.current_run_id
        receipt = json.loads(conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'",
            (tid,),
        ).fetchone()[0])
        assert receipt["classification"] == "unverifiable_app"
        assert receipt["ok"] is False
        assert receipt["checks"][0] == {
            "name": "required", "id": 42,
            "url": "https://github.com/acme/repo/actions/runs/42",
            "head_sha": "a" * 40, "classification": "unverifiable_app",
            "conclusion": status_state, "required_app_id": 17,
        }
        assert "originating GitHub App ID" in receipt["detail"]
        assert task.last_failure_error is not None
        assert "unverifiable_app" in task.last_failure_error
        assert "source pin" in receipt["recovery"]


@pytest.mark.parametrize("app_id", [15368, 17])
def test_only_actions_pinned_contexts_are_proven_by_an_actions_job(status_api, app_id):
    """A green Actions job proves a context pinned to GitHub Actions (app 15368), never one
    pinned to another app that happens to share the job's name."""
    status_api["app_id"] = app_id
    status_api["jobs"] = [{
        "id": 99, "name": "required", "head_sha": "a" * 40,
        "status": "completed", "conclusion": "success",
        "html_url": "https://github.com/acme/repo/actions/runs/5/job/99",
    }]
    receipt = acceptance.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["ok"] is (app_id == 15368)
    assert receipt["classification"] == ("success" if app_id == 15368 else "unverifiable_app")
    status_api["head"] = "b" * 40
    raced = acceptance.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert raced["ok"] is False
    assert raced["classification"] == "stale"


@pytest.mark.parametrize("app_id", [17, 18])
def test_check_run_from_the_pinned_app_proves_it_when_checks_are_readable(status_api, app_id):
    """With Checks readable, any CI app works: only a check run from the pinned app (17)
    proves the context, and no Actions jobs are needed."""
    status_api["runs"] = [{
        "id": 99, "name": "required", "head_sha": "a" * 40,
        "app": {"id": app_id}, "status": "completed", "conclusion": "success",
        "html_url": "https://ci.example/runs/99",
    }]
    receipt = acceptance.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["evidence_source"] == "checks"
    assert receipt["ok"] is (app_id == 17)
    assert receipt["classification"] == ("success" if app_id == 17 else "unverifiable_app")


def test_non_403_checks_refusal_is_auth_not_an_actions_fallback(status_api, monkeypatch):
    """Only the Checks permission refusal (403) falls back; a 404 is the login not seeing the repo."""
    api = acceptance._api

    def refuse(endpoint, **kwargs):
        if "/check-runs" in endpoint:
            raise acceptance._GateAuthError("HTTP 404 on check-runs", status="404")
        assert "/actions/" not in endpoint
        return api(endpoint, **kwargs)

    monkeypatch.setattr(acceptance, "_api", refuse)
    receipt = acceptance.collect_acceptance("acme/repo", "https://github.com/acme/repo/pull/7")
    assert receipt["classification"] == "auth" and receipt["ok"] is False
