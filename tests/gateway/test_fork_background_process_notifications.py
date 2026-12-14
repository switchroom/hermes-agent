"""A local process watch without a canonical session must leave the retry queue."""

import queue

import pytest

from gateway.config import GatewayConfig
from gateway.run import GatewayRunner


@pytest.mark.asyncio
async def test_local_watch_event_without_transport_is_terminal_not_requeued(monkeypatch, tmp_path):
    (tmp_path / "config.yaml").write_text("display:\n  background_process_notifications: all\n", encoding="utf-8")
    monkeypatch.setattr("gateway.run._hermes_home", tmp_path)
    runner = GatewayRunner(GatewayConfig())
    completion_queue = queue.Queue()
    completion_queue.put({
        "type": "watch_match",
        "session_id": "linear-proc",
        "session_key": "linear:orphan-session",
        "platform": "local",
        "chat_type": "dm",
        "chat_id": "linear:orphan-session",
        "profile": "test",
    })

    await runner._drain_watch_notifications(completion_queue)

    assert completion_queue.empty()
