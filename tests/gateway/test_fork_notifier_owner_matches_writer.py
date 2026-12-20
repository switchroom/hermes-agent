"""The fleet's launch shape keeps Kanban subscription writers and the notifier on one name.

Every fleet gateway runs ``HERMES_PROFILE=default`` from the default home with
``multiplex_profiles: false``. Stock Hermes then names the notifier after the launch home
(``default``) and the agent's Kanban tool stamps new subscriptions with the same name, so no
fork-side alias is needed for completions to reach the chat that asked for them.
"""
from pathlib import Path

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.kanban_watchers_notifier import _notifier_collect
from gateway.run import GatewayRunner
from gateway.session_context import _UNSET, _VAR_MAP, set_session_vars
from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_db_notify as kbn


@pytest.fixture(autouse=True)
def _reset_contextvars():
    yield
    for var in _VAR_MAP.values():
        var.set(_UNSET)


def _runner(home, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: home.parent)
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_DB", str(home / "kanban.db"))
    monkeypatch.setenv("HERMES_PROFILE", "default")
    for key in ("HERMES_PROFILE_NAME", "HERMES_AGENT_PROFILE"):
        monkeypatch.delenv(key, raising=False)
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.config = GatewayConfig(multiplex_profiles=False)
    runner._init_runtime_caches()
    runner.adapters = {Platform.TELEGRAM: object()}
    runner._profile_adapters = {}
    runner._kanban_dispatcher_lock_handle = None
    return runner


def test_tool_written_subscription_is_owned_by_the_launch_notifier(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    runner = _runner(home, monkeypatch)
    assert runner._kanban_notifier_profile == runner._primary_profile_name == "default"

    from tools.kanban_tools import _resolve_notify_target
    # A stock gateway turn exports an empty session profile for an unrouted chat.
    set_session_vars(platform="telegram", chat_id="chat", chat_type="dm", profile="")
    target = _resolve_notify_target()
    assert target is not None and target["notifier_profile"] == "default"

    with kbc.connect() as conn:
        task = kb.create_task(conn, title="completion", assignee="default")
        kbn.add_notify_sub(conn, task_id=task, **{**target, "delivery_mode": "notify"})
        kb.complete_task(conn, task, result="finished")
    rows = _notifier_collect(runner, kb, notifier_profile=runner._kanban_notifier_profile,
                             gc_due=False, gc_retention_days=30)
    assert [row["task"].id for row in rows] == [task]


def test_subscription_under_another_name_is_not_claimed(tmp_path, monkeypatch):
    """Native ownership: a row stamped with a name this gateway does not serve stays untouched."""
    home = tmp_path / ".hermes"
    home.mkdir()
    runner = _runner(home, monkeypatch)
    with kbc.connect() as conn:
        task = kb.create_task(conn, title="completion", assignee="default")
        kbn.add_notify_sub(conn, task_id=task, platform="telegram", chat_id="chat",
                           notifier_profile="service-a", delivery_mode="notify")
        kb.complete_task(conn, task, result="finished")
    assert not _notifier_collect(runner, kb, notifier_profile=runner._kanban_notifier_profile,
                                 gc_due=False, gc_retention_days=30)
    assert runner._authorization_adapter(Platform.TELEGRAM, "service-a") is None
