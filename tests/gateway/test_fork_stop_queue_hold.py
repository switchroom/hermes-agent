"""A person's Stop must hold the FIFO before session process cleanup can yield."""

import asyncio
from dataclasses import replace

import pytest

from gateway import session_ancillary
from persistence.core.errors import AuthorityRefusal
from tests.gateway.test_prompt_queued_controls import _call, _connection, _ledger, interactive
from tests.gateway.test_session_authority_cancel_settlement import ACTOR, REF, _authority, _submit
from tests.gateway.test_session_queue_hold import StoppableTurn, _settled


@pytest.mark.asyncio
@pytest.mark.parametrize('resume_early', [False, True])
async def test_stop_holds_follow_up_while_process_cleanup_waits(tmp_path, monkeypatch, resume_early):
    db, authority = _authority(tmp_path, monkeypatch)
    interactive(authority.persistence)
    turn, conn = StoppableTurn(monkeypatch), _connection(authority)
    entered, release = asyncio.Event(), asyncio.Event()
    cleanup = session_ancillary.stop_session_processes

    async def slow_cleanup(owner, ref, agent=None):
        # Only the initial Stop waits. The drain still runs its own turn-boundary cleanup.
        if not entered.is_set():
            entered.set()
            await release.wait()
        await cleanup(owner, ref, agent)

    monkeypatch.setattr(session_ancillary, 'stop_session_processes', slow_cleanup)
    with db:
        await _submit(authority, 'running')
        await asyncio.wait_for(turn.claimed.wait(), 30)
        sent = await _call(conn, 'prompt.submit', submission_id='follow-up', text='follow-up')
        generation = authority._handle(REF).execution_generation
        drain = authority.sessions['s'].task
        stop = asyncio.create_task(_call(conn, 'session.interrupt', execution_generation=generation, hold_queue=True))
        try:
            await asyncio.wait_for(entered.wait(), 30)
            assert turn.release.is_set()
            await asyncio.wait_for(drain, 30)
            assert not stop.done()
            assert turn.ran == ['running']
            assert ('follow-up', 'queued', None) in _ledger(authority.persistence)
            if resume_early:
                # Resume from another viewer, but keep the row queued until Stop returns.
                with monkeypatch.context() as patch:
                    patch.setattr(authority, '_schedule', lambda ref: None)
                    resumed = await _call(_connection(authority), 'prompt.resume_queue')
                    assert 'error' not in resumed, resumed
        finally:
            release.set()
            stopped = await asyncio.wait_for(stop, 30)
        assert 'error' not in stopped, stopped

        if resume_early:
            authority._schedule(REF)  # Cleanup must not reapply the released hold.
        else:
            duplicate = await _call(conn, 'prompt.submit', submission_id='follow-up', text='follow-up')
            assert duplicate['result']['admission_id'] == sent['result']['admission_id']
            await _settled(authority)
            assert turn.ran == ['running']
            resumed = await _call(conn, 'prompt.resume_queue')
            assert 'error' not in resumed, resumed
        await _settled(authority)
        assert turn.ran == ['running', 'follow-up']


@pytest.mark.asyncio
async def test_refused_stop_cannot_hold_the_queue(tmp_path, monkeypatch):
    db, authority = _authority(tmp_path, monkeypatch)
    turn = StoppableTurn(monkeypatch)
    with db:
        await _submit(authority, 'running')
        await asyncio.wait_for(turn.claimed.wait(), 30)
        await _submit(authority, 'follow-up')
        generation = authority._handle(REF).execution_generation
        with pytest.raises(AuthorityRefusal, match='stale_generation'):
            await authority.interrupt(ACTOR, REF, generation - 1, hold_queue=True)
        with pytest.raises(AuthorityRefusal, match='permission_denied'):
            await authority.interrupt(replace(ACTOR, capabilities=frozenset()), REF, generation, hold_queue=True)
        assert not turn.release.is_set()
        turn.release.set()
        await _settled(authority)
        assert turn.ran == ['running', 'follow-up']
