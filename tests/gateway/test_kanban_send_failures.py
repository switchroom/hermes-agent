"""A refused kanban ping counts toward the subscription's failure limit, like any send failure."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from gateway import session_context
from gateway.kanban_watchers_notifier import MAX_SEND_FAILURES, _KanbanNotification
from gateway.platforms.base import SendResult
from tools import kanban_tools


def notification(adapter):
    runner = SimpleNamespace(
        _kanban_rewind=Mock(), _kanban_advance=Mock(), _kanban_unsub=Mock(),
        _kanban_sub_op=Mock(), _deliver_kanban_artifacts=AsyncMock(),
    )
    event = SimpleNamespace(id=7, kind="completed", payload={"summary": "done"})
    sub = {"task_id": "task", "platform": "linear", "chat_id": "issue",
           "thread_id": "session", "delivery_mode": "notify", "last_ping_event_id": 0}
    n = _KanbanNotification(runner, {"sub": sub, "task": None, "events": [event],
                                      "cursor": 7, "old_cursor": 2, "board": "default"},
                            platform_cls=None, sub_fail_counts={})
    n.adapter = adapter
    return n


@pytest.mark.parametrize("retryable", [False, True])
def test_refused_ping_drops_the_subscription_at_the_failure_limit(retryable):
    adapter = SimpleNamespace(send=AsyncMock(return_value=SendResult(
        success=False, error="refused", retryable=retryable)))
    n = notification(adapter)
    for _ in range(MAX_SEND_FAILURES - 1):
        assert asyncio.run(n._send_pings()) is False
    n.runner._kanban_unsub.assert_not_called()
    assert n.runner._kanban_rewind.call_count == MAX_SEND_FAILURES - 1
    assert asyncio.run(n._send_pings()) is False
    assert adapter.send.await_count == MAX_SEND_FAILURES
    n.runner._kanban_unsub.assert_called_once()
    n.runner._kanban_sub_op.assert_not_called()


def test_a_linear_session_subscription_carries_no_reply_anchor(monkeypatch):
    values = {"HERMES_SESSION_PLATFORM": "linear", "HERMES_SESSION_CHAT_ID": "issue",
              "HERMES_SESSION_THREAD_ID": "session", "HERMES_SESSION_MESSAGE_ID": "activity",
              "HERMES_SESSION_PROFILE": "default"}
    monkeypatch.setattr(session_context, "get_session_env", lambda key, default="": values.get(key, default))
    target = kanban_tools._resolve_notify_target()
    assert target["thread_id"] == "session"
    assert "reply_to" not in (target["delivery_metadata"] or {})
