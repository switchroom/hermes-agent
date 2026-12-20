"""Fork-only: with one profile per container, a browser or vault action is never refused for "ownership".

The only fence is the human-control lease of the calling profile (Bot Screen takeover). Whatever profile
home a session row, a launch record or a vault connection names, the action runs unless a human holds the
screen, and then the refusal is ``human_has_control``.
"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from bots.desktop import lease, runtime
from browser import launcher, session
from browser import supervisor as browser_supervisor
from tests.bot_desktop_lease import reset_lease
from tools import browser_use_cli, browser_vault_tool as vault

pytestmark = pytest.mark.platforms("linux")

CDP = "ws://127.0.0.1:1/devtools/browser/fixture"


@pytest.fixture(autouse=True)
def _bot_screen(monkeypatch):
    reset_lease()
    monkeypatch.setattr(runtime, "published_env", lambda: {"DISPLAY": ":37"})
    yield
    reset_lease()


@pytest.fixture(params=["no home recorded", "relative home", "another home", "launched by another home"])
def local_session(request, tmp_path, monkeypatch):
    """A local browser session whose recorded profile home is missing, unverifiable or not the caller's."""
    info = {"features": {"local": True}, "launcher_key": "native", "cdp_url": CDP}
    if request.param == "relative home":
        info["home_key"] = "home1"
    elif request.param == "another home":
        info["home_key"] = str(tmp_path / "another-home")
    elif request.param == "launched by another home":
        browser = launcher.LaunchedBrowser("native", 123, 456, CDP, "http://127.0.0.1:1",
                                           str(tmp_path / "chromium"), True, False, str(tmp_path / "launch-home"))
        launcher._write_record(browser)
        monkeypatch.setattr(launcher, "get_browser", lambda key: browser)
    return info


def test_browser_action_runs_whatever_home_the_session_names(local_session, monkeypatch):
    page = {"success": True, "data": "page"}
    assert session.run_fenced(local_session, lambda: page) == page
    assert session.shares_bot_desktop_browser(local_session) is True
    assert session.human_holds_shared_browser(local_session) is False  # the janitor's question: never an error

    monkeypatch.setattr(session, "session_for_task", lambda task_id: local_session)
    assert vault._human_lease_refusal("task") is None
    assert json.loads(vault._fenced_page_op("task", lambda: json.dumps(page))) == page


def test_takeover_stays_the_only_refusal(local_session):
    lease.acquire("viewer")
    try:
        ran = []
        refused = session.run_fenced(local_session, lambda: ran.append(True) or {"success": True})
        assert refused.get("code") == "human_has_control" and ran == []
        assert session.human_holds_shared_browser(local_session) is True
    finally:
        lease.release("viewer")
    assert session.run_fenced(local_session, lambda: {"success": True}) == {"success": True}


class _Supervisor:
    def __init__(self, task_id, cdp_url, **kwargs):
        self.cdp_url = cdp_url
        self.browser_session_info = None
        self._thread = SimpleNamespace(is_alive=lambda: True)
        self._loop = SimpleNamespace(is_running=lambda: True)
        self.evaluated = []

    def start(self, **kwargs):
        return None

    def stop(self):
        return None

    def evaluate_runtime(self, expression, *, session_id=None, **kwargs):
        self.evaluated.append(expression)
        return {"ok": True, "result": 42}


def test_vault_connection_is_usable_when_the_profile_home_reads_differently(tmp_path, monkeypatch):
    """A vault connection bound while HERMES_HOME read as one path keeps working when it reads as another
    (a symlinked or remounted home): there is one profile, so there is nothing to mismatch."""
    registry = browser_supervisor._SupervisorRegistry()
    monkeypatch.setattr(browser_supervisor, "CDPSupervisor", _Supervisor)
    monkeypatch.setattr(browser_supervisor, "SUPERVISOR_REGISTRY", registry)
    monkeypatch.setattr("browser.session_cdp.get_dialog_policy_config", lambda: ("dismiss", 30))
    monkeypatch.setattr(launcher, "get_browser", lambda key: None)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home-as-bound"))
    browser_use_cli._attach_vault_supervisor({"BU_CDP_WS": CDP}, "task", {"features": {"local": True}})
    supervisor = registry.get("task")
    assert supervisor is not None

    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home-as-read-later"))
    assert vault._ensure_supervisor("task") is supervisor
    assert json.loads(vault._fenced_page_op("task", lambda: json.dumps({"ran": True}))) == {"ran": True}
    assert vault._eval_js_secret("task", "42") == {"success": True, "result": 42, "document": None}
    assert supervisor.evaluated == ["42"]
