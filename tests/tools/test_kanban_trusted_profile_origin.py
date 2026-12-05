"""The gateway's trusted source binding and the board author use one profile identity."""

from types import SimpleNamespace

from gateway.config import Platform
from gateway.run import GatewayRunner
from gateway.session import SessionContext, SessionSource
from tools.kanban_tools import _persisted_identity, _resolve_notify_target


def test_isolated_default_home_binds_origin_to_native_author(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_HOME", str(home / ".hermes"))
    monkeypatch.delenv("HERMES_PROFILE", raising=False)
    monkeypatch.delenv("HERMES_PROFILE_NAME", raising=False)
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="chat", user_id="human",
                           thread_id="topic", profile="default")
    context = SessionContext(source=source, connected_platforms=[], home_channels={},
                             session_key="agent:main:telegram:chat", session_id="conversation")
    runner = SimpleNamespace(config=SimpleNamespace(multiplex_profiles=True), adapters={})
    tokens = GatewayRunner._set_session_env(runner, context)
    try:
        target = _resolve_notify_target()
        assert target["notifier_profile"] == _persisted_identity() == "default"
        assert (target["platform"], target["chat_id"], target["thread_id"]) == ("telegram", "chat", "topic")
    finally:
        GatewayRunner._clear_session_env(runner, tokens)


def test_unblock_from_a_chat_of_another_profile_identity_still_unblocks(tmp_path, monkeypatch):
    """HF-903: a process whose profile pin (``HERMES_PROFILE``, e.g. a launcher's residue in a
    terminal child) names another identity than the chat session's stamped profile. That mismatch
    is about whose chat the notification goes to, not whether the unblock is allowed: the card is
    unblocked and only the chat subscription is skipped."""
    import json

    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_db_notify as kbn
    from tools import kanban_tools as kt

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_HOME", str(home / ".hermes"))
    monkeypatch.setenv("HERMES_PROFILE", "launcher")
    for name in ("HERMES_PROFILE_NAME", "HERMES_KANBAN_TASK"):
        monkeypatch.delenv(name, raising=False)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="blocked", assignee="worker")
        assert kb.block_task(conn, tid, reason="waiting")
    source = SessionSource(platform=Platform.TELEGRAM, chat_id="chat", user_id="human", profile="default")
    context = SessionContext(source=source, connected_platforms=[], home_channels={},
                             session_key="agent:main:telegram:chat", session_id="conversation")
    runner = SimpleNamespace(config=SimpleNamespace(multiplex_profiles=True), adapters={})
    tokens = GatewayRunner._set_session_env(runner, context)
    try:
        target = _resolve_notify_target()
        assert target is not None and target["notifier_profile"] != _persisted_identity()  # premise
        result = json.loads(kt._handle_unblock({"task_id": tid}))
    finally:
        GatewayRunner._clear_session_env(runner, tokens)
    assert result.get("ok") is True and result["status"] == "ready", result
    with kbc.connect_closing() as conn:
        assert kb.get_task(conn, tid).status == "ready"
        assert kbn.list_notify_subs(conn, tid) == []
