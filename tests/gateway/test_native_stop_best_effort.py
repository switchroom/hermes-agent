"""A native Stop is the interrupt plus a best-effort kill of the session's own background processes.

Nothing about a Stop is durable: no process-Stop fence, no typed Stop row. A failed kill is
logged and never gates the next claim.
"""
import asyncio
import shlex
import sys
import uuid

import pytest

from tests.fixtures.storage_holder import raw_holder
from tests.gateway.test_session_authority_cancel_settlement import ACTOR, REF, _authority, _submit, _wire_turn_agent
from tests.gateway.test_session_authority_preadopt_stop import Agent
from tests.waiting import async_wait_until, wait_until

FENCE_PREFIX = 'gateway.process_stop.v1:'


@pytest.fixture
def registry(monkeypatch):
    from terminal_backends import process_registry as module
    registry = module.ProcessRegistry()
    monkeypatch.setattr(module, 'process_registry', registry)
    yield registry
    for process in list(registry._running.values()):
        registry.kill_process(process.id)


def _spawn(registry, tmp_path):
    ready = tmp_path / ('ready-' + uuid.uuid4().hex)
    code = f'import pathlib,threading; pathlib.Path({str(ready)!r}).touch(); threading.Event().wait(120)'
    command = 'exec ' + shlex.join([sys.executable, '-c', code])
    process = registry.spawn_local(command, cwd=str(tmp_path), task_id='s', owner_task_id='s', session_key='route')
    wait_until(ready.exists, timeout=20, what='owned fixture ready')
    return process


def _durable_stop_state(store):
    with raw_holder(store)._read_ctx() as conn:
        fences = conn.execute('SELECT COUNT(*) FROM state_meta WHERE key GLOB ?', (FENCE_PREFIX + '*',)).fetchone()[0]
        controls = conn.execute("SELECT COUNT(*) FROM session_admissions WHERE principal_id='native-process-stop' "
                                "OR json_type(payload_json,'$.native_stop_v1') IS NOT NULL").fetchone()[0]
    return fences, controls


def _running_turn(authority, monkeypatch, agent, spawn=None):
    """Patch execution: 'stopped' spawns (optionally) and waits for its Stop; anything else runs at once."""
    from gateway import session_finite
    started, executed = asyncio.Event(), []

    async def execute(authority, ref, row):
        _wire_turn_agent(authority, row['generation'], agent)
        executed.append(row['request_id'])
        if row['request_id'] == 'stopped':
            if spawn is not None:
                spawn()
            started.set()
            await async_wait_until(lambda: agent.interrupted, timeout=10, what='the Stop reached the turn')
        return 'done'
    monkeypatch.setattr(session_finite, 'execute_finite_admission', execute)
    return started, executed


@pytest.mark.asyncio
async def test_stop_interrupts_the_turn_and_kills_its_background_process_without_a_fence(
        tmp_path, monkeypatch, registry):
    db, authority = _authority(tmp_path, monkeypatch)
    agent = Agent()
    agent.session_id = 's'
    authority.runner._cached_agent_for = lambda route: agent
    children = []
    started, _executed = _running_turn(authority, monkeypatch, agent,
                                      spawn=lambda: children.append(_spawn(registry, tmp_path)))
    with db:
        await _submit(authority, 'stopped')
        await asyncio.wait_for(started.wait(), 20)
        await authority.interrupt(ACTOR, REF, authority._handle(REF).execution_generation)
        assert agent.interrupted
        await async_wait_until(lambda: children[0].exited, timeout=20, what='the background process was killed')
        assert children[0].completion_reason == 'killed'
        # Its completion never wakes the stopped chat.
        assert registry.is_completion_consumed(children[0].id)
        await asyncio.wait_for(authority.sessions['s'].task, 20)
        assert _durable_stop_state(authority.persistence) == (0, 0)


@pytest.mark.asyncio
async def test_a_failed_kill_is_logged_and_never_blocks_the_next_claim(tmp_path, monkeypatch, registry, caplog):
    db, authority = _authority(tmp_path, monkeypatch)
    agent = Agent()
    agent.session_id = 's'
    authority.runner._cached_agent_for = lambda route: agent

    def refuse(*_args, **_kwargs):
        raise OSError('signal refused')
    child = []
    started, executed = _running_turn(authority, monkeypatch, agent,
                                      spawn=lambda: child.append(_spawn(registry, tmp_path)))
    with db:
        await _submit(authority, 'stopped')
        await asyncio.wait_for(started.wait(), 20)
        with monkeypatch.context() as patched:
            patched.setattr(registry, 'kill_process', refuse)
            await authority.interrupt(ACTOR, REF, authority._handle(REF).execution_generation)  # never raises
            assert 'could not kill process' in caplog.text
            await asyncio.wait_for(authority.sessions['s'].task, 20)
        agent.interrupted = False
        await _submit(authority, 'successor')
        await asyncio.wait_for(authority.sessions['s'].task, 20)
        assert executed == ['stopped', 'successor']
        assert _durable_stop_state(authority.persistence) == (0, 0)
        assert not child[0].exited  # nothing pretended the refused kill happened
