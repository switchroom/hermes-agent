"""Two lifecycle invariants, using real SQLite and a local GitHub HTTP contract."""
import json
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli.kanban_db_connect import connect


def _job(job_id, name, conclusion="success", status="completed", sha="a" * 40):
    return {"id": job_id, "name": name, "status": status, "conclusion": conclusion,
            "head_sha": sha, "html_url": f"https://github.com/acme/repo/actions/runs/1/job/{job_id}"}


@pytest.fixture
def github(tmp_path, monkeypatch, request):
    """A loopback GitHub. ``request.param`` picks the check-evidence source the login gets:
    ``"checks"`` serves check runs; ``"actions_jobs"`` (the default) refuses the Checks API with
    HTTP 403, as for a fine-grained token, so acceptance must read Actions jobs instead."""
    source = getattr(request, "param", "actions_jobs")
    state = {"conclusion": "success", "head": "a" * 40, "reads": 0, "requests": [], "source": source}

    def required_rows(sha, key):
        row = _job(42, "required", state["conclusion"], sha=sha,
                   status="in_progress" if state["conclusion"] == "pending" else "completed")
        if key == "check_runs":
            row["app"] = {"id": 15368}
        if state.get("stale"):
            row["head_sha"] = "b" * 40
        rows = [] if state.get("missing") else [row]
        optional = [{**row, **_job(1000 + i, "optional", "skipped", sha=sha)} for i in range(100)]
        value = [{"total_count": 100 + len(rows), key: optional}, {"total_count": 100 + len(rows), key: rows}]
        if state.get("race"):
            state["race"]()
        if state.get("head_change"):
            state["head"] = "b" * 40
        return value

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            state["requests"].append(self.path)
            sha = state["head"]
            if self.path == "/graphql":
                value = {"data": {"repository": {"pullRequest": {
                    "headRefOid": sha, "baseRefName": "main", "state": "OPEN",
                    "baseRef": {"branchProtectionRule": {"requiredStatusChecks": state.get(
                        "required", [{"context": "required", "app": {"databaseId": 15368}}])}}}}}}
            elif "/rules/branches/" in self.path:
                value = [[]]
            elif ("/check-runs" in self.path or "/check-suites" in self.path) and source == "checks":
                assert "filter=latest" in self.path
                value = required_rows(sha, "check_runs")
            elif "/check-runs" in self.path or "/check-suites" in self.path:
                # What a fine-grained PAT gets: it cannot be granted the Checks permission.
                self.send_error(403, "Resource not accessible by personal access token")
                return
            elif "/jobs" in self.path:
                assert "filter=latest" in self.path
                run_id = int(self.path.split("/actions/runs/")[1].split("/")[0])
                if "workflow_runs" in state:
                    jobs = state["workflow_runs"][run_id]
                    value = [{"total_count": len(jobs), "jobs": jobs}]
                else:
                    value = required_rows(sha, "jobs")
            elif "/actions/runs?" in self.path:
                assert f"head_sha={sha}" in self.path
                runs = state.get("unprotected_runs") or [
                    {"id": run_id, "head_sha": sha} for run_id in state.get("workflow_runs", [7])]
                value = [{"total_count": len(runs), "workflow_runs": runs}]
            elif "/statuses" in self.path:
                value = [[]]
            elif "/pulls/" in self.path:
                value = {"head": {"sha": sha}, "base": {"ref": "main"}, "state": "open"}
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(value).encode())

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    shim = tmp_path / "bin"
    shim.mkdir()
    gh = shim / "gh"
    # Like real gh, an HTTP refusal exits 1 naming the status on stderr.
    gh.write_text(f"#!{sys.executable}\nimport sys,urllib.error,urllib.request\n"
                  f"u='http://127.0.0.1:{server.server_port}/'+sys.argv[2]\n"
                  "try:\n    print(urllib.request.urlopen(u).read().decode())\n"
                  "except urllib.error.HTTPError as e:\n"
                  "    sys.exit(f'gh: {e.reason} (HTTP {e.code})')\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(shim) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    kb.init_db()
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("github", ["checks", "actions_jobs"], indirect=True)
@pytest.mark.platforms("linux")
def test_pr_completion_requires_current_required_evidence(github):
    """Checks API first; a login refused Checks (HTTP 403) reads the Actions jobs instead.
    Either source must show the required context green on the current head."""
    with connect() as conn:
        for conclusion in ("failure", "pending", "cancelled", "timed_out", "action_required", "neutral", "skipped", None, "success"):
            github.update(conclusion=conclusion, head="a" * 40)
            tid = kb.create_task(conn, title="Publish", completion_contract="acme/repo")
            ok = kb.complete_task(conn, tid, result="done", metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
            assert ok is (conclusion == "success")
            task = kb.get_task(conn, tid)
            assert (task.status == "done") is ok
            receipts = [json.loads(r[0]) for r in conn.execute(
                "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,))]
            assert receipts and receipts[-1]["head_sha"] == "a" * 40
            assert receipts[-1]["evidence_source"] == github["source"]
            if not ok:
                assert task.status in {"running", "ready", "blocked", "review"}
                assert "retry" in receipts[-1]["recovery"]
                assert receipts[-1]["checks"][0]["id"] == 42
        for fault in ("missing", "stale", "head_change"):
            github.update(conclusion="success", head="a" * 40)
            github[fault] = True
            tid = kb.create_task(conn, title=fault, completion_contract="acme/repo")
            assert not kb.complete_task(conn, tid, result="done", metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
            assert kb.get_task(conn, tid).status != "done"
            github.pop(fault)
        # Omission and a sibling repository cannot downgrade the stored declaration.
        tid = kb.create_task(conn, title="publish", completion_contract="acme/repo")
        assert not kb.complete_task(conn, tid, summary="local green")
        assert not kb.complete_task(conn, tid, result="done", metadata={"published_pr": "https://github.com/other/repo/pull/7"})
        before = len(github["requests"])
        if github["source"] == "checks":
            assert not [r for r in github["requests"] if "/actions/" in r]
        local = kb.create_task(conn, title="local", completion_contract="local-only")
        assert kb.complete_task(conn, local, summary="https://github.com/acme/repo/pull/7 is background context")
        assert len(github["requests"]) == before


def _complete_via_actions(conn, github, required, workflow_runs):
    github.update(conclusion="success", head="a" * 40, required=required, workflow_runs=workflow_runs)
    tid = kb.create_task(conn, title="actions", completion_contract="acme/repo")
    ok = kb.complete_task(conn, tid, result="done",
                          metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
    receipt = [json.loads(r[0]) for r in conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,))][-1]
    assert (kb.get_task(conn, tid).status == "done") is ok
    return ok, receipt


@pytest.mark.platforms("linux")
def test_required_checks_are_read_from_latest_actions_jobs(github):
    """A fine-grained PAT cannot be granted Checks, so check-runs 403 even with green CI.
    Required contexts the GitHub Actions app may satisfy are then read from Actions jobs on the
    exact head instead: the newest job of that name wins, and anything not green stays refused."""
    actions = [{"context": "tests", "app": {"databaseId": 15368}},
               {"context": "lint", "app": None}]
    with connect() as conn:
        # An older failed attempt in another workflow run is superseded by the newer green job.
        ok, receipt = _complete_via_actions(conn, github, actions, {
            11: [_job(500, "tests", "failure")], 12: [_job(600, "tests"), _job(601, "lint")]})
        assert ok and receipt["classification"] == "success"
        assert receipt["evidence_source"] == "actions_jobs"
        assert {(c["name"], c["id"]) for c in receipt["checks"]} == {("tests", 600), ("lint", 601)}

        for jobs, expected in (([_job(600, "tests", "failure"), _job(601, "lint")], "failure"),
                               ([_job(600, "tests", None, "in_progress"), _job(601, "lint")], "pending"),
                               ([_job(601, "lint")], "missing"),
                               ([_job(600, "tests", sha="b" * 40), _job(601, "lint")], "stale")):
            ok, receipt = _complete_via_actions(conn, github, actions, {12: jobs})
            assert not ok and receipt["classification"] == expected

        # A context pinned to a non-Actions app is never satisfied by an Actions job of that name.
        ok, receipt = _complete_via_actions(conn, github, [{"context": "tests", "app": {"databaseId": 1}}],
                                            {12: [_job(600, "tests")]})
        assert not ok and receipt["classification"] == "unverifiable_app"
        assert receipt["checks"] == [{"name": "tests", "head_sha": "a" * 40,
                                      "classification": "unverifiable_app", "required_app_id": 1}]
        # Checks is read first; only its 403 sent acceptance to the Actions jobs.
        assert [r for r in github["requests"] if "/check-runs" in r]


@pytest.mark.platforms("linux")
def test_same_context_required_from_two_apps_stays_blocked_on_actions_alone(github):
    """The latest Actions job satisfies only its own pin, even with two matching names."""
    required = [{"context": "tests", "app": {"databaseId": app}} for app in (15368, 17)]
    with connect() as conn:
        ok, receipt = _complete_via_actions(conn, github, required, {
            12: [_job(600, "tests")], 11: [_job(500, "tests", "failure")]})
    assert not ok and receipt["classification"] == "unverifiable_app"
    assert {(row["classification"], row.get("id"), row.get("required_app_id"))
            for row in receipt["checks"]} == {("success", 600, None), ("unverifiable_app", None, 17)}


def _run(run_id, conclusion="success", status="completed", event="pull_request", sha="a" * 40):
    return {"id": run_id, "name": "ci", "event": event, "status": status, "conclusion": conclusion,
            "run_attempt": 1, "head_sha": sha,
            "html_url": f"https://github.com/acme/repo/actions/runs/{run_id}"}


def _complete_unprotected(conn, github, runs):
    """No branch protection or ruleset requires a check (GitHub Free private repos cannot)."""
    github.update(conclusion="success", head="a" * 40, required=[], unprotected_runs=runs)
    tid = kb.create_task(conn, title="unprotected", completion_contract="acme/repo")
    ok = kb.complete_task(conn, tid, result="done",
                          metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
    receipt = [json.loads(r[0]) for r in conn.execute(
        "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,))][-1]
    assert (kb.get_task(conn, tid).status == "done") is ok
    assert receipt["evidence_source"] == "actions_runs_unprotected"
    assert receipt["required"] == []
    return ok, receipt


@pytest.mark.platforms("linux")
def test_unprotected_base_accepts_green_exact_head_actions_runs(github):
    with connect() as conn:
        ok, receipt = _complete_unprotected(conn, github, [
            _run(70), _run(71, "skipped", event="push"), _run(72, "neutral")])
    assert ok and receipt["classification"] == "success"
    assert [(c["id"], c["event"], c["classification"]) for c in receipt["checks"]] == [
        (70, "pull_request", "success"), (71, "push", "success"), (72, "pull_request", "success")]


@pytest.mark.platforms("linux")
def test_unprotected_base_without_actions_runs_still_refuses(github):
    with connect() as conn:
        # A run from an unrelated event is not CI evidence for the PR head.
        ok, receipt = _complete_unprotected(conn, github, [_run(70, event="workflow_dispatch")])
    assert not ok and receipt["classification"] == "missing"
    assert receipt["checks"] == []
    assert "No repository-required checks" in receipt["detail"] and "local-only" in receipt["detail"]


@pytest.mark.platforms("linux")
def test_unprotected_base_refuses_a_pending_actions_run(github):
    with connect() as conn:
        ok, receipt = _complete_unprotected(conn, github, [_run(70), _run(71, None, "in_progress")])
    assert not ok and receipt["classification"] == "pending"
    assert "every GitHub Actions run" in receipt["detail"]


@pytest.mark.platforms("linux")
def test_unprotected_base_refuses_a_failed_actions_run(github):
    with connect() as conn:
        ok, receipt = _complete_unprotected(conn, github, [_run(70), _run(71, "failure", event="push")])
        assert not ok and receipt["classification"] == "failure"
        ok, receipt = _complete_unprotected(conn, github, [_run(70, "cancelled")])
        assert not ok and receipt["classification"] == "infra"


@pytest.mark.platforms("linux")
def test_protected_base_never_falls_back_to_unprotected_runs(github):
    """With a required context configured, green unrelated Actions runs cannot stand in for it."""
    github.update(conclusion="success", head="a" * 40,
                  required=[{"context": "tests", "app": {"databaseId": 15368}}],
                  workflow_runs={12: [_job(601, "lint")]})
    with connect() as conn:
        tid = kb.create_task(conn, title="protected", completion_contract="acme/repo")
        assert not kb.complete_task(conn, tid, result="done",
                                    metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        receipt = [json.loads(r[0]) for r in conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,))][-1]
    assert receipt["evidence_source"] == "actions_jobs"
    assert receipt["classification"] == "missing"
    assert receipt["checks"] == [{"name": "tests", "classification": "missing", "head_sha": "a" * 40}]


# --- #122689: acceptance must read the repo as the ASSIGNEE profile's gh login ---


@pytest.mark.parametrize("github", ["checks", "actions_jobs"], indirect=True)
@pytest.mark.platforms("linux")
def test_acceptance_receipts_and_terminal_write_share_run_ownership(github):
    with connect() as conn:
        for conclusion in ("success", "failure"):
            tid = kb.create_task(conn, title="race", completion_contract="acme/repo")
            owner = kb.claim_task(conn, tid)
            run_id = owner.current_run_id
            def reclaim():
                with connect() as rival:
                    assert kb.block_task(rival, tid, reason="Reassigned during acceptance")
                    assert kb.unblock_task(rival, tid)
                    github["replacement"] = kb.claim_task(rival, tid).current_run_id
            github.update(conclusion=conclusion, race=reclaim)
            assert not kb.complete_task(conn, tid, result="done", expected_run_id=run_id,
                metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
            assert kb.get_task(conn, tid).current_run_id == github["replacement"]
            assert github["replacement"] != run_id
            assert kb.get_task(conn, tid).status != "done"
            assert conn.execute("SELECT count(*) FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,)).fetchone()[0] == 0
            github.pop("race")
