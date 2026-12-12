"""Which title stage is allowed to spend a platform rename.

Titling is two-stage: a derived slice of the user's own words lands inline, and
the model's version replaces it a moment later. A local sidebar wants both. A
Discord thread or a Telegram topic wants only the second — renaming twice lands
on the same name at twice the cost, and Discord allows two channel renames per
ten minutes, so the throwaway can be the one that survives.
"""

from __future__ import annotations

import asyncio
import json
import types
import weakref

import pytest

from gateway.config import Platform
from gateway.session import SessionSource
from gateway.run import GatewayRunner
from gateway.run_turn_runner import TurnRunner


def _attach(lane):
    """Attach the title callback for *lane* and return (callback, renames)."""
    renames: list = []
    source = types.SimpleNamespace(platform=Platform.SLACK if lane == "slack" else Platform.DISCORD,
                                   chat_id="chan-1", chat_type="dm", thread_id="thread-1")

    runner = types.SimpleNamespace(
        _is_telegram_topic_lane=lambda src: lane == "telegram",
        _is_discord_auto_thread_lane=lambda src: lane == "discord",
        _is_relay_discord_channel_lane=lambda src: False,
        _recover_discord_auto_thread_source=lambda src, key: src,
        _schedule_telegram_topic_title_rename=(
            lambda src, sid, title: renames.append(title)
        ),
        _schedule_discord_semantic_thread_rename=(
            lambda src, sid, title: renames.append(title)
        ),
        _schedule_slack_assistant_thread_title=(
            lambda src, sid, title: renames.append(title)
        ),
    )
    holder = types.SimpleNamespace(
        _runner=runner,
        _attach_session_title_callback=TurnRunner._attach_session_title_callback,
    )
    agent = types.SimpleNamespace(session_id="sess-1")
    holder._attach_session_title_callback(
        holder, agent, types.SimpleNamespace(source=source, session_key="key-1")
    )
    return agent._on_session_title, renames


@pytest.mark.parametrize("lane", ["telegram", "discord", "slack"])
def test_the_rename_waits_for_the_model_title(lane):
    callback, renames = _attach(lane)

    callback("fix the flaky auth test in log", "derived")
    callback("My manual session name", "user")
    assert renames == []

    callback("Fix flaky auth test", "llm")
    assert renames == ["Fix flaky auth test"]


@pytest.mark.anyio
async def test_slack_title_scheduling_uses_the_receiving_adapter_and_workspace():
    calls = []
    delivered = asyncio.Event()

    class Adapter:
        async def _set_assistant_thread_title(self, channel, thread, title, *, team_id, semantic):
            calls.append((channel, thread, title, team_id, semantic))
            delivered.set()

    receiving = Adapter()
    other = Adapter()
    runner = object.__new__(GatewayRunner)
    runner.config = types.SimpleNamespace(multiplex_profiles=True)
    runner.adapters = {Platform.SLACK: receiving}
    runner._profile_adapters = {"routed": {Platform.SLACK: other}}
    source = SessionSource(platform=Platform.SLACK, chat_id="D123", chat_type="dm",
                           thread_id="171234.0001", scope_id="T1", profile="routed")
    source._transport_adapter_ref = weakref.ref(receiving)
    runner._schedule_slack_assistant_thread_title(source, "session-1", "Fleet thread title settings")
    await asyncio.wait_for(delivered.wait(), timeout=2)
    assert calls == [("D123", "171234.0001", "Fleet thread title settings", "T1", True)]


@pytest.mark.parametrize("platform,chat_type,thread_id", [
    (Platform.SLACK, "group", "171234.0001"),
    (Platform.SLACK, "dm", None),
    (Platform.TELEGRAM, "dm", "171234.0001"),
])
def test_slack_title_scheduling_refuses_other_surfaces(platform, chat_type, thread_id):
    scheduled = []
    runner = object.__new__(GatewayRunner)
    runner._schedule_rename_from_title_thread = lambda *args: scheduled.append(args)
    source = SessionSource(platform=platform, chat_id="chat", chat_type=chat_type, thread_id=thread_id)
    runner._schedule_slack_assistant_thread_title(source, "session-1", "Semantic title")
    assert scheduled == []


def _thread_source(thread_id="thread-1", **fields):
    return SessionSource(
        platform=Platform.DISCORD, chat_id=thread_id, chat_type="thread", thread_id=thread_id, **fields,
    )


_OPENING = _thread_source(
    message_id="opening-message", auto_thread_created=True, auto_thread_initial_name="Opening words",
)


def _attach_in_thread(current, entry_origin, row_origin=None, get_session=None):
    """Attach the title callback for an unmarked in-thread follow-up *current* whose routing entry
    holds *entry_origin* (and whose session row holds *row_origin*), through the REAL lane
    predicate and recovery. Returns (agent, scheduled renames)."""
    scheduled: list = []
    entry = types.SimpleNamespace(session_id="sess-1", origin=entry_origin)
    record = types.SimpleNamespace(origin_json=json.dumps(row_origin.to_dict())) if row_origin else None
    store = types.SimpleNamespace(sessions=types.SimpleNamespace(get=get_session or {"sess-1": record}.get))
    runner = types.SimpleNamespace(
        session_store=types.SimpleNamespace(
            lookup_by_session_key={"key-1": entry}.get, _persistence_for_key={"key-1": store}.get,
        ),
        _is_telegram_topic_lane=lambda src: False,
        _is_relay_discord_channel_lane=lambda src: False,
        _schedule_discord_semantic_thread_rename=lambda src, sid, title: scheduled.append((src, sid, title)),
    )
    for name in ("_is_discord_auto_thread_lane", "_recover_discord_auto_thread_source"):
        setattr(runner, name, types.MethodType(getattr(GatewayRunner, name), runner))
    holder = types.SimpleNamespace(
        _runner=runner,
        _attach_session_title_callback=TurnRunner._attach_session_title_callback,
    )
    agent = types.SimpleNamespace(session_id="sess-1")
    holder._attach_session_title_callback(
        holder, agent, types.SimpleNamespace(source=current, session_key="key-1")
    )
    return agent, scheduled




_UNREADABLE_CALLS: list = []


def _unreadable(session_id):
    _UNREADABLE_CALLS.append(session_id)
    raise RuntimeError("state.db unavailable")






