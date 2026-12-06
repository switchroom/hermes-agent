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

@pytest.mark.platforms("posix")
def test_acceptance_runs_gh_as_the_assignee_profile(tmp_path, monkeypatch):
    """The gh child env carries the assignee's own GH credentials (its .env),
    never the ambient/launch residue, and an invisible repo is classified
    `auth` naming the repository — not a retryable `infra` failure."""
    from pathlib import Path

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text("GH_TOKEN=b-token\nBWS_ACCESS_TOKEN=b-vault\n"
                                        "OP_SERVICE_ACCOUNT_TOKEN=b-op\n", encoding="utf-8")
    # Ambient residue that must NOT decide the login.
    monkeypatch.setenv("GH_TOKEN", "launch-token")
    monkeypatch.setenv("GH_CONFIG_DIR", "/nonexistent/launch/gh")

    env_dump = tmp_path / "gh_env.json"
    shim = tmp_path / "bin"
    shim.mkdir()
    gh = shim / "gh"
    gh.write_text(f"#!{sys.executable}\nimport json, os\n"
                  f"json.dump(dict(os.environ), open({str(env_dump)!r}, 'w'))\n"
                  "print(json.dumps({'data': {'repository': None}}))\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(shim) + os.pathsep + os.environ["PATH"])
    kb.init_db()
    with connect() as conn:
        tid = kb.create_task(conn, title="as-b", completion_contract="acme/repo", assignee="b")
        assert not kb.complete_task(conn, tid, result="done",
                                    metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        assert kb.get_task(conn, tid).status != "done"
        receipts = [json.loads(r[0]) for r in conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,))]
        assert receipts[-1]["classification"] == "auth"
        assert "acme/repo" in receipts[-1]["detail"]
    captured = json.loads(env_dump.read_text())
    assert captured["GH_TOKEN"] == "b-token"
    # gh never needs the profile's vault bootstrap token, even though its .env holds one.
    assert "BWS_ACCESS_TOKEN" not in captured and "OP_SERVICE_ACCOUNT_TOKEN" not in captured
    assert captured.get("GH_CONFIG_DIR") != "/nonexistent/launch/gh"
    assert "credentials" in (kb.get_task(conn, tid).last_failure_error or "")


@pytest.mark.platforms("posix")
def test_assignee_without_own_gh_login_never_falls_through_to_ambient_login(tmp_path, monkeypatch):
    """An assignee profile with no GH_TOKEN/GH_CONFIG_DIR of its own must not inherit the
    launch user's ~/.config/gh (HOME/XDG_CONFIG_HOME stay the launch process's): gh is pinned
    to a profile-owned config dir, its 'not logged in' exit is classified `auth` naming the profile."""
    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text("", encoding="utf-8")
    monkeypatch.setenv("GH_TOKEN", "launch-token")
    monkeypatch.setenv("GH_CONFIG_DIR", "/nonexistent/launch/gh")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "launch-xdg"))

    env_dump = tmp_path / "gh_env.json"
    shim = tmp_path / "bin"
    shim.mkdir()
    gh = shim / "gh"
    # Real gh: GH_CONFIG_DIR wins; a config dir without hosts.yml means "not logged in" (exit 4).
    gh.write_text(f"#!{sys.executable}\nimport json, os, pathlib, sys\n"
                  f"pathlib.Path({str(env_dump)!r}).write_text(json.dumps(dict(os.environ)), encoding='utf-8')\n"
                  "if 'GH_CONFIG_DIR' in os.environ and not os.path.exists(os.environ['GH_CONFIG_DIR']):\n"
                  "    sys.exit(4)\n"
                  "print(json.dumps({'data': {'repository': None}}))\n")
    gh.chmod(0o755)
    monkeypatch.setenv("PATH", str(shim) + os.pathsep + os.environ["PATH"])
    kb.init_db()
    with connect() as conn:
        tid = kb.create_task(conn, title="as-b", completion_contract="acme/repo", assignee="b")
        assert not kb.complete_task(conn, tid, result="done",
                                    metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        receipt = json.loads(conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,)).fetchone()[0])
    assert receipt["classification"] == "auth"
    assert "'b'" in receipt["detail"] and "no login" in receipt["detail"]
    captured = json.loads(env_dump.read_text(encoding="utf-8-sig"))
    assert captured["GH_CONFIG_DIR"] == str(assignee_home / "gh")
    assert "GH_TOKEN" not in captured and "GITHUB_TOKEN" not in captured


@pytest.mark.platforms("posix")
def test_gh_env_carries_only_gh_credentials_not_the_whole_profile_scope(tmp_path, monkeypatch):
    """#134669: gh needs only its own login, so the child env must not overlay the assignee
    profile's entire secret scope — provider keys and adapter secrets stay out — while the
    #122689 identity guarantees still hold (the assignee's own GH_TOKEN wins over ambient)."""
    from hermes_cli.kanban_pr_acceptance import _gh_env

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text(
        "GH_TOKEN=b-token\nWEIXIN_ADAPTER_SECRET=wx-secret-xyz\nPROVIDER_API_KEY=sk-zzz-999\n",
        encoding="utf-8")
    # Ambient residue that must not decide the login.
    monkeypatch.setenv("GH_TOKEN", "launch-token")

    env = _gh_env(str(assignee_home)) or {}
    assert env["GH_TOKEN"] == "b-token"  # assignee identity preserved over ambient
    assert "WEIXIN_ADAPTER_SECRET" not in env  # non-gh profile secret stays out
    assert "PROVIDER_API_KEY" not in env  # the assignee's provider key stays out too
    # Ambient GH_CONFIG_DIR is dropped and no fail-closed pin fires (a GH_TOKEN exists),
    # so gh's config dir is simply absent from the child env.
    assert "GH_CONFIG_DIR" not in env


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("token_key", ["GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN"])
def test_enterprise_only_profile_still_gets_the_fail_closed_pin(tmp_path, monkeypatch, token_key):
    """Every acceptance call targets github.com, where gh ignores the enterprise token vars and
    GH_HOST. A profile holding only an enterprise login therefore has no github.com login: it
    must get the pin, not fall through to the launcher's ~/.config/gh/hosts.yml (#134669)."""
    from hermes_cli.kanban_pr_acceptance import _gh_env

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text(f"GH_HOST=ghe.corp\n{token_key}=ghe-token\n", encoding="utf-8")
    monkeypatch.setenv("GH_TOKEN", "launch-token")

    env = _gh_env(str(assignee_home)) or {}
    assert env.get("GH_TOKEN") != "launch-token"
    assert token_key not in env and "GH_HOST" not in env
    assert env["GH_CONFIG_DIR"] == str(assignee_home / "gh")


@pytest.mark.platforms("posix")
def test_gh_env_drops_ambient_enterprise_login_on_loginless_profile(tmp_path, monkeypatch):
    """#134669 follow-up: the enterprise login keys are on no strip list, so an ambient
    GHE token (the launcher's) surviving into a routed profile with no gh login of its
    own would satisfy the fail-closed check and run gh as the launcher — the #122689
    identity leak for GitHub Enterprise. The trio must be dropped, and the pin must fire."""
    from hermes_cli.kanban_pr_acceptance import _gh_env

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text("OPENAI_API_KEY=sk-aaa\n", encoding="utf-8")
    # Ambient enterprise login the launcher happens to carry.
    monkeypatch.setenv("GH_HOST", "ghe.corp")
    monkeypatch.setenv("GH_ENTERPRISE_TOKEN", "launch-ghe")
    monkeypatch.setenv("GITHUB_ENTERPRISE_TOKEN", "launch-ghe-2")

    env = _gh_env(str(assignee_home)) or {}
    assert "GH_HOST" not in env and "GH_ENTERPRISE_TOKEN" not in env
    assert "GITHUB_ENTERPRISE_TOKEN" not in env
    # No login of its own survived, so the fail-closed pin fires instead of a fall-through.
    assert env["GH_CONFIG_DIR"] == str(assignee_home / "gh")


@pytest.mark.platforms("posix")
def test_gh_env_keeps_the_assignee_profiles_own_proxy(tmp_path, monkeypatch):
    """A routed child loses the launcher's .env, so a proxy in the assignee's own .env must still
    reach gh or it cannot reach github.com; a proxy is not a login, so the pin still fires."""
    from hermes_cli.kanban_pr_acceptance import _gh_env

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text("HTTPS_PROXY=http://corp-proxy:3128\nNO_PROXY=localhost\n",
                                        encoding="utf-8")

    env = _gh_env(str(assignee_home)) or {}
    assert env["HTTPS_PROXY"] == "http://corp-proxy:3128" and env["NO_PROXY"] == "localhost"
    assert env["GH_CONFIG_DIR"] == str(assignee_home / "gh")


@pytest.mark.platforms("posix")
def test_gh_env_empty_transport_var_in_assignee_env_clears_the_inherited_one(tmp_path, monkeypatch):
    """``NO_PROXY=`` in the assignee's .env clears a shell-wide ``NO_PROXY=*`` (else gh would bypass
    the assignee's proxy); an empty login key still is no login, so the pin fires."""
    from hermes_cli.kanban_pr_acceptance import _gh_env

    launch_home = tmp_path / "home"
    launch_home.mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(launch_home))
    monkeypatch.setenv("NO_PROXY", "*")
    assignee_home = launch_home / "profiles" / "b"
    assignee_home.mkdir(parents=True)
    (assignee_home / ".env").write_text("GH_TOKEN=\nHTTPS_PROXY=http://corp-proxy:3128\nNO_PROXY=\n",
                                        encoding="utf-8")

    env = _gh_env(str(assignee_home)) or {}
    assert env["HTTPS_PROXY"] == "http://corp-proxy:3128" and env["NO_PROXY"] == ""
    assert "GH_TOKEN" not in env and env["GH_CONFIG_DIR"] == str(assignee_home / "gh")


def test_assigned_card_with_unresolvable_profile_is_auth_not_ambient(tmp_path, monkeypatch):
    """A card assigned to a profile that no longer exists must not run gh as the completing
    process's ambient login: classification `auth` naming the profile, gh never invoked."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty-bin"))  # any gh spawn would fail as infra
    kb.init_db()
    with connect() as conn:
        tid = kb.create_task(conn, title="as-ghost", completion_contract="acme/repo", assignee="ghost")
        assert not kb.complete_task(conn, tid, result="done",
                                    metadata={"published_pr": "https://github.com/acme/repo/pull/7"})
        receipt = json.loads(conn.execute(
            "SELECT payload FROM task_events WHERE task_id=? AND kind='pr_acceptance'", (tid,)).fetchone()[0])
    assert receipt["classification"] == "auth"
    assert "'ghost'" in receipt["detail"] and "cannot be resolved" in receipt["detail"]
