"""HF-867: a chat reply a planned restart cuts off is resumed and finished, not written off.

The stop drain marks a still-running chat turn ``resume_pending`` and the next start schedules an
empty-text resume turn for it. Two things wrote that turn off anyway:

1. the resume note told the model, on interactive chats, to report "session restored", ask what the
   user wants next, and skip the unfinished work, so the cut-off reply was never finished;
2. the interrupt notice told the chat the turn "will not be run again" and to resend it.

A turn the user already stopped (``/stop``) is still abandoned: it is never parked for resume.
"""
import time
from unittest.mock import AsyncMock, patch

import pytest

from gateway.config import GatewayConfig
from gateway.run import build_resume_recovery_note
from gateway.session import SessionStore
from gateway.session_settlement_recovery import (
    RESTART_INTERRUPT_NOTICE,
    RESTART_RESUME_NOTICE,
    SHUTDOWN_INTERRUPT_NOTICE,
    SHUTDOWN_RESUME_NOTICE,
    _PARKED_FOR_RESUME,
    owner_stop_notice,
    park_for_resume,
    parked_for_resume,
    stopped_before_shutdown,
)
from tests.gateway.restart_test_helpers import make_restart_runner, make_restart_source


@pytest.fixture(autouse=True)
def _clean_parks():
    _PARKED_FOR_RESUME.clear()
    yield
    _PARKED_FOR_RESUME.clear()


# --- 1. the startup resume note finishes the cut-off reply -------------------------------------


@pytest.mark.parametrize('reason', ['restart_timeout', 'shutdown_timeout'])
def test_interactive_auto_resume_note_finishes_the_cut_off_turn(reason):
    note = build_resume_recovery_note(reason, '', interactive=True)
    assert 'CONTINUE the interrupted task to completion' in note
    assert 'ask what they would like to do next' not in note
    assert 'skip any unfinished work' not in note
    assert 'Do not stop to ask the user what to do next' in note
    assert 'already appear in the history' in note  # recorded tool calls are still not re-run


def test_new_user_message_while_resume_pending_still_wins():
    note = build_resume_recovery_note('restart_timeout', 'something else', interactive=True)
    assert "Address the user's NEW message below FIRST" in note
    assert note.endswith('\n\nsomething else')


# --- 2. the interrupt notice tells a parked chat the reply will continue -----------------------


def _interrupted(message):
    return {'result': {'interrupted': True, 'interrupt_message': message}}


@pytest.mark.parametrize(('cause', 'resumed', 'written_off'), [
    ('Gateway restarting', RESTART_RESUME_NOTICE, RESTART_INTERRUPT_NOTICE),
    ('Gateway shutting down', SHUTDOWN_RESUME_NOTICE, SHUTDOWN_INTERRUPT_NOTICE),
])
def test_parked_chat_turn_is_told_it_will_continue(cause, resumed, written_off):
    row = {'admission_id': 'adm-1', 'target_session_id': 'sess-1', 'principal_id': 'person'}
    assert owner_stop_notice(_interrupted(cause), 'interrupted', row) == written_off
    park_for_resume('sess-1')
    notice = owner_stop_notice(_interrupted(cause), 'interrupted', row)
    assert notice == resumed and notice is not None
    assert 'will not be run again' not in notice and 'Send your message again' not in notice


def test_user_stop_keeps_no_notice_even_when_parked():
    park_for_resume('sess-1')
    row = {'admission_id': 'adm-1', 'target_session_id': 'sess-1'}
    assert owner_stop_notice(_interrupted('Stop requested'), 'interrupted', row) is None
    assert owner_stop_notice({'result': {'interrupted': True}}, 'interrupted', row) is None


def test_parks_ignore_non_string_ids():
    park_for_resume(object())
    park_for_resume(None)
    assert not _PARKED_FOR_RESUME
    assert parked_for_resume(None) is False


# --- 3. the stop drain parks a running chat turn, never a stopped one ---------------------------


class _Agent:
    """Instance-dict interrupt state with the fields ``AIAgent`` keeps (``InterruptControlMixin``)."""

    def __init__(self, requested=False, message=None, reason=None):
        self._interrupt_requested = requested
        self._interrupt_message = message
        self._tool_interrupt_reason = reason

    def interrupt(self, message=None):
        self._interrupt_requested = True
        self._interrupt_message = message


def _user_stopped():
    """A turn the user stopped, through the real ``interrupt()`` (as /stop does)."""
    agent = _RealInterruptAgent()
    agent.interrupt(None)
    assert agent._tool_interrupt_reason == 'user interrupt'
    return agent


class _RealInterruptAgent:
    """Bare carrier for the real ``InterruptControlMixin`` methods, so the interrupt and redirect
    state under test is the state production code writes, not a hand-made copy."""

    def __init__(self, *, model_request_active=False):
        import threading

        from agent.interrupt_control import InterruptControlMixin

        self._interrupt_requested = False
        self._interrupt_message = None
        self._tool_interrupt_reason = None
        self._pending_redirect = None
        self._pending_redirect_lock = threading.Lock()
        self._executing_tools = False
        self._execution_thread_id = None
        self._active_children = []
        self._active_children_lock = threading.Lock()
        self.quiet_mode = True
        self._model_request_active = threading.Event()
        if model_request_active:
            self._model_request_active.set()
        self.interrupt = InterruptControlMixin.interrupt.__get__(self)
        self.redirect = InterruptControlMixin.redirect.__get__(self)
        self.hard_interrupt = InterruptControlMixin.hard_interrupt.__get__(self)


def _redirect_pending():
    """A turn with a mid-request correction pending, produced by the real ``redirect()``."""
    agent = _RealInterruptAgent(model_request_active=True)
    assert agent.redirect('actually, use the other file') is True
    assert (agent._interrupt_requested, agent._interrupt_message, agent._tool_interrupt_reason) == (
        True, None, None)
    return agent


def test_stopped_before_shutdown_reads_only_user_stops():
    from unittest.mock import MagicMock

    assert stopped_before_shutdown(_Agent()) is False
    assert stopped_before_shutdown(_user_stopped()) is True  # /stop
    assert stopped_before_shutdown(_Agent(True, None, 'explicit stop requested')) is True  # hard Stop
    assert stopped_before_shutdown(_Agent(True, 'next task', 'user sent a new message')) is True
    # A pending redirect/steer is a correction, not a Stop: the restart cuts it off and must park it.
    assert stopped_before_shutdown(_redirect_pending()) is False
    assert stopped_before_shutdown(_Agent(True, 'Gateway restarting', 'gateway shutdown')) is False
    assert stopped_before_shutdown(_Agent(True, 'Gateway shutting down', 'gateway shutdown')) is False
    assert stopped_before_shutdown(MagicMock()) is False


@pytest.mark.asyncio
@pytest.mark.parametrize('restart', [True, False])
async def test_drain_parks_running_chat_turn_and_skips_user_stopped_one(tmp_path, restart):
    runner, adapter = make_restart_runner()
    adapter.disconnect = AsyncMock()
    runner._restart_drain_timeout = 0.05
    runner._restart_requested = restart
    store = SessionStore(sessions_dir=tmp_path, config=GatewayConfig())
    running = store.get_or_create_session(make_restart_source(chat_id='111'))
    stopped = store.get_or_create_session(make_restart_source(chat_id='222'))
    runner.session_store = store
    # A mark left from earlier in this stop must be dropped too, not merely not added.
    assert store.mark_resume_pending(stopped.session_key, 'restart_timeout') is True
    park_for_resume(stopped.session_id)
    runner._running_agents = {
        running.session_key: _Agent(),
        stopped.session_key: _user_stopped(),  # the user's Stop is still unwinding
    }

    with patch('gateway.status.remove_pid_file'), patch('gateway.status.publish_runtime_status'):
        await runner.stop(restart=restart)

    reason = 'restart_timeout' if restart else 'shutdown_timeout'
    assert store._entries[running.session_key].resume_pending is True
    assert store._entries[running.session_key].resume_reason == reason
    assert parked_for_resume(running.session_id)
    assert store._entries[stopped.session_key].resume_pending is False
    assert not parked_for_resume(stopped.session_id)


@pytest.mark.asyncio
@pytest.mark.parametrize('restart', [True, False])
async def test_drain_still_parks_a_turn_with_a_redirect_pending(tmp_path, restart):
    """A restart that lands while the user is steering (redirect pending) must not write the reply
    off: the correction is not a Stop, so the turn and its earlier resume mark are kept (HF-867)."""
    runner, adapter = make_restart_runner()
    adapter.disconnect = AsyncMock()
    runner._restart_drain_timeout = 0.05
    runner._restart_requested = restart
    store = SessionStore(sessions_dir=tmp_path, config=GatewayConfig())
    steering = store.get_or_create_session(make_restart_source(chat_id='555'))
    runner.session_store = store
    assert store.mark_resume_pending(steering.session_key, 'restart_timeout') is True
    park_for_resume(steering.session_id)
    runner._running_agents = {steering.session_key: _redirect_pending()}

    with patch('gateway.status.remove_pid_file'), patch('gateway.status.publish_runtime_status'):
        await runner.stop(restart=restart)

    assert store._entries[steering.session_key].resume_pending is True
    assert parked_for_resume(steering.session_id)


@pytest.mark.asyncio
async def test_pre_drain_mark_is_dropped_when_the_user_stops_during_the_drain(tmp_path):
    """/stop during the drain takes the turn out of ``_running_agents``: even though the drain then
    times out on other work, the stopped turn must not be resumed at the next start."""
    runner, adapter = make_restart_runner()
    adapter.disconnect = AsyncMock()
    store = SessionStore(sessions_dir=tmp_path, config=GatewayConfig())
    stopped = store.get_or_create_session(make_restart_source(chat_id='333'))
    busy = store.get_or_create_session(make_restart_source(chat_id='444'))
    runner.session_store = store
    runner._running_agents = {stopped.session_key: _Agent(), busy.session_key: _Agent()}

    async def drain(timeout, cron_timeout):
        runner._running_agents.pop(stopped.session_key)  # /stop force-cleans the running slot
        return {}, True

    runner._drain_active_agents = drain
    from gateway.run import GatewayRunner

    ctx = GatewayRunner._StopContext(deferred_count=lambda: 0, started_at=time.monotonic())
    await runner._stop_drain_active_work(0.05, ctx)

    assert ctx.timed_out is True
    assert store._entries[stopped.session_key].resume_pending is False
    assert not parked_for_resume(stopped.session_id)
    assert store._entries[busy.session_key].resume_pending is True
    assert parked_for_resume(busy.session_id)
