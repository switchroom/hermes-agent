"""Fork-only: with one profile per container, a browser or vault action is never refused for "ownership".

The only fence is the human-control lease of the calling profile (Bot Screen takeover). Whatever profile
home a session row, a launch record or a vault connection names, the action runs unless a human holds the
screen, and then the refusal is ``human_has_control``.
"""
from __future__ import annotations

import json

import pytest

from bots.desktop import lease, runtime
from browser import launcher, session
from tests.bot_desktop_lease import reset_lease
from tools import browser_vault_tool as vault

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
