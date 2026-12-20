"""A restart that cuts a native chat turn off never runs that turn again by itself (fork-only test).

Stock behaviour, which this fork keeps: the stop marks the session ``resume_pending`` and tells the
chat "send any message after the restart and I'll try to resume". Every native chat turn leaves a
canonical admission row, and any such row (queued, started, unknown or terminal) means the canonical
FIFO owns the restart decision, so the startup auto-resume schedules nothing for that session. The
marker stays, and the person's NEXT message carries the resume note.

The cases are the ones that must never re-run on their own after a later restart: a turn the drain
or a person's Stop settled ``interrupted``, a turn that ``failed``, a turn that finished, a turn
lost mid-run (recovered ``unknown``, then resolved), and input still queued behind one.
"""
import asyncio
from contextlib import closing
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.run_turn_runner import TurnRunner
from gateway.session import SessionEntry, SessionStore
from gateway.session_authority import SessionAuthority
from gateway.turn_context import TurnContext
from persistence.conversation.sessions import NewSession
from persistence_assembly import open_persistence, profile_scope
from tests.gateway.fixtures.storage_handles import storage_handle
from tests.gateway.restart_test_helpers import make_restart_runner, make_restart_source

KEY = 'agent:main:telegram:dm:c'


def _authority(tmp_path, runner, *, settle=None, resolve_lost=False, leave_queued=False, session_id='sid'):
    """The previous owner admitted and started one turn. ``settle`` is how that owner ended it
    (``None``: it died mid-turn, so the next start recovers the row ``unknown``); ``resolve_lost``
    then resolves that unknown row the way boot settlement or a Discard does."""
    db = open_persistence(profile_scope(home=tmp_path))
    epoch = db.runtime.begin_epoch(instance_id='stopped')
    db.sessions.create(NewSession(session_id=session_id, source='telegram'))
    row, _ = db.admissions.admit(epoch=epoch, principal_id='human', session_id=session_id,
                                 request_id='turn', payload={'text': 'do the long job'})
    started = db.admissions.claim(epoch=epoch, session_id=session_id)
    if settle is not None:
        db.admissions.settle(epoch=epoch, admission_id=row.admission_id,
                             generation=started.generation, outcome=settle)
    if leave_queued:
        db.admissions.admit(epoch=epoch, principal_id='human', session_id=session_id,
                            request_id='next', payload={'text': 'sent during the drain'})
    epoch = db.runtime.begin_epoch(instance_id='restarted')
    db.admissions.recover(epoch=epoch)
    if resolve_lost:
        db.admissions.resolve_unknown(epoch=epoch, admission_id=row.admission_id,
                                      generation=started.generation, owner_settle=True)
    return db, SessionAuthority(runner, profile_id='profile', instance_id='restarted', epoch=epoch,
                                persistence=storage_handle(tmp_path))


def _marked_entry(session_id='sid'):
    now = datetime.now()
    return SessionEntry(session_key=KEY, session_id=session_id, created_at=now, updated_at=now,
                        origin=make_restart_source(chat_id='c'), platform=Platform.TELEGRAM, chat_type='dm',
                        resume_pending=True, resume_reason='restart_timeout', last_resume_marked_at=now)


def _restarted_runner(entry):
    runner, _adapter = make_restart_runner()
    runner._persist_active_agents = MagicMock()
    runner._run_startup_resume_event = AsyncMock()
    runner.session_store._entries = {entry.session_key: entry}
    return runner


def _next_message(runner, entry, text):
    """What the model is handed for the person's next message, and what the transcript stores.
    The turn reads the restarted gateway's own session store (the marker it left in place)."""
    turn_runner = SimpleNamespace(session_store=runner.session_store, _delivery_adapter_for=lambda _source: None)
    ctx = TurnContext(message=text, context_prompt='', history=[], source=entry.origin,
                      session_id=entry.session_id, session_key=entry.session_key, run_generation=1)
    persisted, _stamp = TurnRunner(turn_runner, ctx)._prepare_turn_message(
        [{'role': 'assistant', 'content': 'working'}])
    return ctx.message, persisted


@pytest.mark.asyncio
@pytest.mark.parametrize('previous_turn', [
    pytest.param({'settle': 'interrupted'}, id='cut-off-by-the-restart-or-stopped-by-the-person'),
    pytest.param({'settle': 'failed'}, id='failed'),
    pytest.param({'settle': 'completed'}, id='finished'),
    pytest.param({}, id='lost-mid-turn-still-unknown'),
    pytest.param({'resolve_lost': True}, id='lost-mid-turn-then-resolved'),
    pytest.param({'settle': 'interrupted', 'leave_queued': True}, id='queued-input-behind-it'),
])
async def test_next_start_schedules_no_resume_and_the_next_message_resumes(tmp_path, previous_turn):
    entry = _marked_entry()
    runner = _restarted_runner(entry)
    db, authority = _authority(tmp_path, runner, **previous_turn)
    with closing(db), closing(authority.persistence):
        runner.session_authorities = [authority]
        # Boot, then an adapter reconnect (platform scoped), then another boot pass: never a resume.
        assert runner._schedule_resume_pending_sessions() == 0
        assert runner._schedule_resume_pending_sessions(Platform.TELEGRAM) == 0
        assert runner._schedule_resume_pending_sessions() == 0
        await asyncio.sleep(0)
    runner._run_startup_resume_event.assert_not_called()
    assert KEY not in runner._running_agents  # no slot was claimed for a resume turn
    assert runner.session_store._entries[KEY].resume_pending is True  # still marked for the person

    message, persisted = _next_message(runner, entry, 'continue')
    assert '[System note:' in message and 'gateway restart' in message
    assert 'NEW message below comes first' in message and 'If it asks to continue' in message
    assert message.endswith('\n\ncontinue')
    assert persisted == 'continue'  # the transcript keeps the person's own words


class _RunningAgent:
    """A chat turn still running when the stop begins (interrupt state as ``AIAgent`` keeps it)."""

    def __init__(self):
        self._interrupt_requested = False
        self._interrupt_message = None
        self._tool_interrupt_reason = None

    def interrupt(self, message=None):
        self._interrupt_requested = True
        self._interrupt_message = message


@pytest.mark.asyncio
async def test_a_real_stop_marks_the_chat_and_the_restarted_gateway_waits_for_the_person(tmp_path):
    """End to end over a real stop and a reloaded session store: the drain times out, the running
    chat turn is marked, the new process leaves it alone, and the next message resumes it."""
    sessions_dir = tmp_path / 'sessions'
    old, adapter = make_restart_runner()
    adapter.disconnect = AsyncMock()
    old._restart_drain_timeout = 0
    store = SessionStore(sessions_dir=sessions_dir, config=GatewayConfig())
    entry = store.get_or_create_session(make_restart_source(chat_id='c'))
    old.session_store = store
    old._running_agents = {entry.session_key: _RunningAgent()}
    with patch('gateway.status.remove_pid_file'), patch('gateway.status.publish_runtime_status'):
        await old.stop(restart=True)
    assert store._entries[entry.session_key].resume_pending is True
    assert store._entries[entry.session_key].resume_reason == 'restart_timeout'

    new, _adapter = make_restart_runner()
    new._persist_active_agents = MagicMock()
    new._run_startup_resume_event = AsyncMock()
    new.session_store = SessionStore(sessions_dir=sessions_dir, config=GatewayConfig())
    new.session_store._ensure_loaded()  # what startup does before scheduling resumes
    reloaded = new.session_store._entries[entry.session_key]
    assert reloaded.resume_pending is True
    db, authority = _authority(tmp_path / 'home', new, settle='interrupted', session_id=entry.session_id)
    with closing(db), closing(authority.persistence):
        new.session_authorities = [authority]
        assert new._schedule_resume_pending_sessions() == 0
        await asyncio.sleep(0)
    new._run_startup_resume_event.assert_not_called()
    assert new.session_store._entries[entry.session_key].resume_pending is True

    message, persisted = _next_message(new, reloaded, 'carry on')
    assert 'gateway restart' in message and message.endswith('\n\ncarry on')
    assert persisted == 'carry on'
