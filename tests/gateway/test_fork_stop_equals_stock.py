"""Stop on this fork is stock Hermes Stop, on both paths.

Messaging ``/stop`` ends the background processes the chat started, once, through
``gateway/stop_processes.py``, and says how many. The Desktop, Mobile and web Stop button
(``session.interrupt``) stops the turn only: the chat's background processes keep running and
their results are still delivered when they finish.

The fork used to add its own kill on both paths (it also swallowed the killed job's result). This
file pins that nothing of it is left. Real process registry and real child processes.
"""
import asyncio
import shlex
import sys
import uuid

import pytest

from tests.gateway.test_messaging_stop_owner_turn import _owner, _until
from tests.gateway.test_prompt_queued_controls import _call, _connection, _ledger, interactive
from tests.gateway.test_session_authority_cancel_settlement import REF, _authority, _submit
from tests.gateway.test_session_queue_hold import StoppableTurn
from tests.waiting import wait_until

pytestmark = pytest.mark.platforms('posix')


@pytest.fixture
def registry(monkeypatch):
    """A registry of this test's own, with every ``kill_process`` call recorded."""
    from terminal_backends import process_registry as module
    registry = module.ProcessRegistry()
    monkeypatch.setattr(module, 'process_registry', registry)
    registry.kills = []
    kill = registry.kill_process

    def recorded(session_id, **kwargs):
        registry.kills.append((session_id, kwargs.get('source'), kwargs.get('consume_output')))
        return kill(session_id, **kwargs)
    registry.kill_process = recorded
    yield registry
    for process in list(registry._running.values()):
        kill(process.id)


def _job(registry, tmp_path, *, owner, session_key):
    """A background job of the chat: it runs until its ``finish`` file appears, then prints a result."""
    ready, finish = (tmp_path / (name + uuid.uuid4().hex) for name in ('ready-', 'finish-'))
    code = ('import pathlib,time; pathlib.Path({ready!r}).touch()\n'
            'while not pathlib.Path({finish!r}).exists(): time.sleep(0.05)\n'
            'print("JOB_RESULT_OK")').format(ready=str(ready), finish=str(finish))
    job = registry.spawn_local('exec ' + shlex.join([sys.executable, '-c', code]), cwd=str(tmp_path),
                               task_id=owner, owner_task_id=owner, session_key=session_key)
    wait_until(ready.exists, timeout=20, what='background job ready')
    return job, finish


@pytest.mark.asyncio
async def test_messaging_stop_ends_the_chats_processes_once_and_reports_the_count(monkeypatch, tmp_path, registry):
    from agent.i18n import t
    from gateway.platforms.event import MessageEvent
    from gateway.session_authority import SessionAuthority, initialize_session_authority
    from gateway.session_ingress import admit_message
    from gateway.session_ingress_context import native_callback
    from hermes_constants import get_hermes_home

    runner, adapter, _sent = _owner(monkeypatch)
    # Between turns, with the chat known to the session owner: a follow-up is queued, not claimed.
    monkeypatch.setattr(SessionAuthority, '_schedule', lambda self, ref: None)
    monkeypatch.setattr(runner, '_read_user_config', lambda: {'approvals': {'destructive_slash_confirm': False}})
    authority = await initialize_session_authority(runner, profile_id='default', instance_id='owner')
    runner._wire_adapter_handlers(adapter)
    source = adapter.build_source(chat_id='42', chat_type='dm', user_id='42')
    follow_up = MessageEvent(text='B', source=source, message_id='B')
    with native_callback(runner, follow_up, get_hermes_home()):
        waiter = asyncio.create_task(admit_message(authority, follow_up))
        await _until(lambda: authority.waiters)
    key = runner.session_store._generate_session_key(source)
    owner = runner.session_store.peek_session_id(key)
    assert authority.logical_owner(owner) in authority.sessions, 'the session owner does not hold this chat'
    mine, _ = _job(registry, tmp_path, owner=owner, session_key=key)
    other, _ = _job(registry, tmp_path, owner='another-session', session_key='agent:main:discord:dm:another-chat')

    stop = MessageEvent(text='/stop', source=source)
    with native_callback(runner, stop, get_hermes_home()):
        reply = await runner._handle_message(stop)
    await asyncio.wait_for(waiter, 5)

    assert t('gateway.stop.processes_stopped', count=1) in str(reply), reply
    assert mine.exited and mine.completion_reason == 'killed'
    assert not other.exited, "another chat's process was stopped"
    # One kill, by the stock sweep, which leaves the job's result unconsumed: no second, house kill.
    assert registry.kills == [(mine.id, 'gateway.stop', False)]


@pytest.mark.asyncio
async def test_desktop_stop_ends_the_turn_and_leaves_background_processes_running_and_deliverable(
        tmp_path, monkeypatch, registry):
    db, authority = _authority(tmp_path, monkeypatch)
    interactive(authority.persistence)
    turn = StoppableTurn(monkeypatch)
    turn.agent.session_id = 's'
    authority.runner._cached_agent_for = lambda route: turn.agent
    with db:
        await _submit(authority, 'running')
        await asyncio.wait_for(turn.claimed.wait(), 30)
        # The running turn's own background job, asked to report when it finishes.
        job, finish = _job(registry, tmp_path, owner='s', session_key='route')
        registry.arm_completion_notice(job)

        # Desktop's, Mobile's and the web app's Stop button: ``session.interrupt`` with ``hold_queue``.
        reply = await _call(_connection(authority), 'session.interrupt', hold_queue=True,
                            execution_generation=authority._handle(REF).execution_generation)
        assert 'error' not in reply, reply
        await asyncio.wait_for(authority.sessions['s'].task, 30)
        assert turn.release.is_set(), 'the Stop never reached the running turn'
        assert [row[:2] for row in _ledger(authority.persistence)] == [('running', 'terminal')]

        assert registry.kills == [], 'the Stop button killed a background process'
        assert not job.exited
        assert not registry.is_completion_consumed(job.id)

        # The job then finishes on its own: its result is queued for the chat, whole.
        finish.touch()
        await asyncio.to_thread(wait_until, lambda: job.exited, 20, what='background job finished')
        notice = await asyncio.to_thread(registry.completion_queue.get, True, 20)
    assert (notice['type'], notice['session_id'], notice['session_key']) == ('completion', job.id, 'route')
    assert notice['exit_code'] == 0 and 'JOB_RESULT_OK' in str(notice)
    assert not registry.is_completion_consumed(job.id)
    assert registry.kills == []
