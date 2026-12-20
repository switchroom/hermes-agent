"""A stop whose drain times out interrupts a running chat turn: the old owner settles that turn's
admission ``interrupted`` (terminal) and marks the session ``resume_pending``. Nothing is left queued
or unknown, so canonical recovery has nothing to run and startup auto-resume is the only thing that
can pick the turn up (#159325). It defers to the canonical FIFO while that FIFO still owns open work
for the session (a queued, started or unknown admission), never for the history of a session the
stopping owner marked.

A turn the owner did not settle is lost: it goes ``unknown``, belongs to the ledger and is never
re-run (#172999), also after it is resolved and only history is left. Real SQLite store, session
store and ``SessionAuthority``, booted through ``initialize_session_authority``."""
import asyncio
from contextlib import closing
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from agent.turn_failure_copy import LOST_CHAT_TURN_NOTICE
from gateway.config import GatewayConfig
from gateway.session import SessionEntry, SessionStore
from gateway.session_authority import LiveSession, initialize_session_authority
from gateway.session_contract import SessionRef
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from tests.gateway.fixtures.storage_handles import storage_handle
from tests.gateway.restart_test_helpers import make_restart_runner, make_restart_source


def _stopped_owner(tmp_path, *, settle_outcome=None, queued_behind=False, principal_id="human"):
    """The previous owner admitted and started one turn on ``sid``; *settle_outcome* is how its stop
    ended that turn (``None``: it died with the turn still started). Returns the store and that turn."""
    db = open_persistence(profile_scope(home=tmp_path))
    epoch = db.runtime.begin_epoch(instance_id="stopped")
    db.sessions.create(NewSession(session_id="sid", source="telegram"))
    row, _ = db.admissions.admit(epoch=epoch, principal_id=principal_id, session_id="sid",
                                 request_id="turn", payload={"text": "a long task"})
    started = db.admissions.claim(epoch=epoch, session_id="sid")
    if settle_outcome is not None:
        db.admissions.settle(epoch=epoch, admission_id=row.admission_id,
                             generation=started.generation, outcome=settle_outcome)
    if queued_behind:
        db.admissions.admit(epoch=epoch, principal_id="human", session_id="sid",
                            request_id="next", payload={"text": "sent during the drain"})
    return db, started


def _marked_runner(tmp_path, reason="shutdown_timeout"):
    """A runner whose one chat route names ``sid`` and carries a fresh resume marker for *reason*."""
    runner, adapter = make_restart_runner()
    runner._persist_active_agents = MagicMock()
    adapter.handle_message = AsyncMock()
    source = make_restart_source()
    key = runner._session_key_for_source(source)
    runner.session_store = SessionStore(sessions_dir=tmp_path / "sessions", config=GatewayConfig())
    runner.session_store._ensure_loaded()
    runner.session_store._entries[key] = SessionEntry(
        session_key=key, session_id="sid", created_at=datetime.now(), updated_at=datetime.now(), origin=source,
        resume_pending=True, resume_reason=reason, last_resume_marked_at=datetime.now())
    return runner, adapter, key


async def _restart(tmp_path, runner):
    """The restarted owner's authority, through the production boot path."""
    authority = await initialize_session_authority(runner, profile_id="profile", instance_id="restarted",
                                                   persistence=storage_handle(tmp_path), register=False)
    runner.session_authorities = [authority]
    return authority


async def _auto_resumed(runner, adapter) -> int:
    scheduled = runner._schedule_resume_pending_sessions()
    await asyncio.gather(*list(runner._background_tasks))
    assert adapter.handle_message.await_count == scheduled
    return scheduled


@pytest.mark.asyncio
async def test_a_drain_interrupted_turn_is_auto_resumed_at_startup(tmp_path):
    runner, adapter, key = _marked_runner(tmp_path)
    db, _turn = _stopped_owner(tmp_path, settle_outcome="interrupted")
    with closing(db):
        await _restart(tmp_path, runner)
        assert await _auto_resumed(runner, adapter) == 1
    event = adapter.handle_message.await_args.args[0]
    assert event.internal and event.text == ""
    assert event.source.chat_id == runner.session_store._entries[key].origin.chat_id


@pytest.mark.asyncio
@pytest.mark.parametrize("settle_outcome,queued_behind", [(None, False), ("interrupted", True)],
                         ids=["started-turn-recovered-unknown", "input-queued-behind-it"])
async def test_open_canonical_work_still_owns_the_restart(tmp_path, settle_outcome, queued_behind):
    runner, adapter, _key = _marked_runner(tmp_path)
    db, _turn = _stopped_owner(tmp_path, settle_outcome=settle_outcome, queued_behind=queued_behind)
    with closing(db):
        await _restart(tmp_path, runner)
        assert await _auto_resumed(runner, adapter) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("resolved_by", ["boot", "store", "owner"])
async def test_a_lost_turn_is_never_auto_resumed_once_it_is_resolved(tmp_path, resolved_by):
    """The stop marked the session and was killed before the turn settled. ``boot``: an automation
    turn, settled ``interrupted`` by boot recovery itself. ``store``: a resolution written straight to
    the store. ``owner``: the owner's own resolution (a chat's lost-turn settlement, a Discard), here
    of a turn fenced ``unknown`` while serving, on a session a later stop marked."""
    runner, adapter, key = _marked_runner(tmp_path)
    db, turn = _stopped_owner(tmp_path, principal_id="automation:route" if resolved_by == "boot" else "human")
    with closing(db):
        authority = await _restart(tmp_path, runner)
        if resolved_by == "store":
            assert await _auto_resumed(runner, adapter) == 0  # still unknown: the FIFO owns it
            db.admissions.resolve_unknown(epoch=authority.epoch, admission_id=turn.admission_id,
                                          generation=turn.generation, notice=LOST_CHAT_TURN_NOTICE, owner_settle=True)
        elif resolved_by == "owner":
            assert runner.session_store.mark_resume_pending(key, "shutdown_timeout")
            authority.sessions["sid"] = LiveSession(make_restart_source(), key)
            authority._schedule = lambda ref: None
            await authority.resolve_unknown_as_owner(SessionRef("profile", "sid"), turn.admission_id, turn.generation,
                                                     notice=LOST_CHAT_TURN_NOTICE, owner_settle=True)
        settled = db.admissions.get(admission_id=turn.admission_id)
        assert (settled.status, settled.outcome) == ("terminal", "interrupted")
        assert await _auto_resumed(runner, adapter) == 0


@pytest.mark.asyncio
async def test_a_crash_left_turn_still_defers_to_admission_history(tmp_path):
    """``restart_interrupted`` is promoted from a crash-left turn marker after boot recovery ran, so
    nothing could drop it there: that turn was lost, and its settled row still keeps it from resuming."""
    runner, adapter, _key = _marked_runner(tmp_path, reason="restart_interrupted")
    db, _turn = _stopped_owner(tmp_path, settle_outcome="interrupted")
    with closing(db):
        await _restart(tmp_path, runner)
        assert await _auto_resumed(runner, adapter) == 0
