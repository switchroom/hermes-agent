"""A stop whose drain times out interrupts a running chat turn: the old owner settles that turn's
admission ``interrupted`` (terminal) and marks the session ``resume_pending``. Nothing is left queued
or unknown, so canonical recovery has nothing to run and startup auto-resume is the only thing that
can pick the turn up (#159325). It defers to the canonical FIFO only while that FIFO still owns open
work for the session (a queued, started or unknown admission), never for admission history."""
import asyncio
from contextlib import closing
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from gateway.session import SessionEntry
from gateway.session_authority import SessionAuthority
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from tests.gateway.fixtures.storage_handles import close_storage_handles, storage_handle
from tests.gateway.restart_test_helpers import make_restart_runner, make_restart_source


def _restarted_authority(tmp_path, runner, *, settle_outcome=None, queued_behind=False):
    """The previous owner admitted and started one turn on ``sid``; *settle_outcome* is how its stop
    ended that turn (``None``: it died with the turn still started). Returns the store and the
    restarted owner's authority, after its boot recovery."""
    db = open_persistence(profile_scope(home=tmp_path))
    epoch = db.runtime.begin_epoch(instance_id="stopped")
    db.sessions.create(NewSession(session_id="sid", source="telegram"))
    row, _ = db.admissions.admit(epoch=epoch, principal_id="human", session_id="sid",
                                 request_id="turn", payload={"text": "a long task"})
    started = db.admissions.claim(epoch=epoch, session_id="sid")
    if settle_outcome is not None:
        db.admissions.settle(epoch=epoch, admission_id=row.admission_id,
                             generation=started.generation, outcome=settle_outcome)
    if queued_behind:
        db.admissions.admit(epoch=epoch, principal_id="human", session_id="sid",
                            request_id="next", payload={"text": "sent during the drain"})
    epoch = db.runtime.begin_epoch(instance_id="restarted")
    db.admissions.recover(epoch=epoch)
    return db, SessionAuthority(runner, profile_id="profile", instance_id="restarted", epoch=epoch,
                                persistence=storage_handle(tmp_path))


def _runner_with_drain_interrupted_session():
    runner, adapter = make_restart_runner()
    runner._persist_active_agents = MagicMock()
    adapter.handle_message = AsyncMock()
    source = make_restart_source()
    key = runner._session_key_for_source(source)
    entry = SessionEntry(session_key=key, session_id="sid", created_at=datetime.now(),
                         updated_at=datetime.now(), origin=source, resume_pending=True,
                         resume_reason="shutdown_timeout", last_resume_marked_at=datetime.now())
    runner.session_store._entries = {key: entry}
    return runner, adapter, entry


@pytest.mark.asyncio
async def test_a_drain_interrupted_turn_is_auto_resumed_at_startup(tmp_path):
    runner, adapter, entry = _runner_with_drain_interrupted_session()
    db, authority = _restarted_authority(tmp_path, runner, settle_outcome="interrupted")
    with closing(db):
        runner.session_authorities = [authority]
        assert runner._schedule_resume_pending_sessions() == 1
        await asyncio.gather(*list(runner._background_tasks))
    adapter.handle_message.assert_awaited_once()
    event = adapter.handle_message.await_args.args[0]
    assert event.internal and event.text == ""
    assert event.source.chat_id == entry.origin.chat_id


@pytest.mark.asyncio
@pytest.mark.parametrize("settle_outcome,queued_behind", [(None, False), ("interrupted", True)],
                         ids=["started-turn-recovered-unknown", "input-queued-behind-it"])
async def test_open_canonical_work_still_owns_the_restart(tmp_path, settle_outcome, queued_behind):
    runner, adapter, _entry = _runner_with_drain_interrupted_session()
    db, authority = _restarted_authority(tmp_path, runner, settle_outcome=settle_outcome,
                                         queued_behind=queued_behind)
    with closing(db):
        runner.session_authorities = [authority]
        assert runner._schedule_resume_pending_sessions() == 0
        await asyncio.gather(*list(runner._background_tasks))
    adapter.handle_message.assert_not_called()
