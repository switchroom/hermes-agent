"""The claim path is stock: its viewer frame is published on the owner loop, and a wake is consumed once.

The fork used to publish a claim's ``session.info`` from a reader thread after the claim returned,
and to consume the drain's wake (``rescan``) at the start of each attempt. Both are gone: the stamp
publishes inside the claim (``_stamp_claim``), and the wake is consumed right before the claim's
write, whose head check sends the drain back to re-read when input landed meanwhile. These tests pin
that behaviour together with the fork's remaining Stop changes (process kill, queue hold): no input
is lost and none runs twice. Real SessionAuthority + state.db.
"""
import asyncio
import threading

import pytest

from gateway import session_ancillary
from tests.gateway.test_prompt_queued_controls import _call, _connection, _ledger, interactive
from tests.gateway.test_session_authority_cancel_settlement import REF, _authority, _submit
from tests.gateway.test_session_queue_hold import StoppableTurn, _settled


def _watch(live):
    """Every frame the session publishes, with the thread that published it."""
    seen = []
    live.event_stream.observers.add(lambda frame: seen.append((frame['params'], threading.current_thread())))
    return seen


def _claim_frames(seen):
    """``(message.start, the entry right after it)`` for every claim the stream announced."""
    return [(entry, seen[index + 1] if index + 1 < len(seen) else (None, None))
            for index, entry in enumerate(seen) if entry[0]['type'] == 'message.start']


def _assert_each_claim_published_its_running_snapshot(seen, texts):
    """Each claim's start frame is followed at once by its running snapshot, both from the owner loop
    (settlement frames may come from a storage worker, as on stock)."""
    claims = _claim_frames(seen)
    assert len(claims) == len(texts), [frame['type'] for frame, _thread in seen]
    owner = threading.current_thread()
    for ((start, start_thread), (info, info_thread)), text in zip(claims, texts):
        assert info is not None and info['type'] == 'session.info', 'the claim did not publish its viewer frame'
        assert info['execution_generation'] == start['execution_generation']
        assert info['payload']['running'] is True
        head = info['payload']['pending'][0]
        assert (head['text'], head['status']) == (text, 'started')
        assert start_thread is owner and info_thread is owner, 'the claim published a frame off the owner loop'


@pytest.mark.asyncio
async def test_a_claim_publishes_its_viewer_frame_on_the_owner_loop_before_it_returns(tmp_path, monkeypatch):
    db, authority = _authority(tmp_path, monkeypatch)
    monkeypatch.setattr(authority, '_schedule', lambda ref: None)  # this test drives the claim itself
    live = authority.sessions['s']
    with db:
        receipt = await _submit(authority, 'first')
        seen = _watch(live)
        live.rescan = True  # the wake that started this drain
        claimed, first = await authority._claim_next(REF, live)
        # Nothing is left to arrive later: both frames exist the moment the claim returns.
        assert [frame['type'] for frame, _thread in seen] == ['message.start', 'session.info']
    assert first['admission_id'] == receipt.admission_id
    assert (claimed['admission_id'], claimed['status']) == (receipt.admission_id, 'started')
    assert seen[1][0]['execution_generation'] == claimed['generation']
    _assert_each_claim_published_its_running_snapshot(seen, ['first'])
    assert live.rescan is False, 'the claim did not consume the wake it served'
    assert not [t.name for t in threading.enumerate() if t.name.startswith('session-claim-reader')]


@pytest.mark.asyncio
async def test_an_idle_claim_consumes_its_wake_so_the_drain_exits(tmp_path, monkeypatch):
    db, authority = _authority(tmp_path, monkeypatch)
    live = authority.sessions['s']
    live.rescan = True
    with db:
        assert await authority._claim_with_retry(REF, live) == (None, None)
        assert live.rescan is False, 'an idle claim left its wake set: the drain would never exit'
        authority._schedule(REF)
        await _settled(authority)  # a real drain over an empty FIFO ends instead of spinning
    assert live.rescan is False


@pytest.mark.asyncio
async def test_input_landing_during_the_claim_read_runs_exactly_once(tmp_path, monkeypatch):
    from gateway import session_finite
    from persistence.sqlite.authority.admissions import SQLiteAdmissionRepository

    db, authority = _authority(tmp_path, monkeypatch)
    live = authority.sessions['s']
    seen, ran, reads = _watch(live), [], []
    loop = asyncio.get_running_loop()

    async def execute(owner, ref, row):
        ran.append(row['payload']['text'])
        return 'done'
    monkeypatch.setattr(session_finite, 'execute_finite_admission', execute)
    real = SQLiteAdmissionRepository.list

    def read_then_input_arrives(self, *args, **kwargs):
        rows = real(self, *args, **kwargs)
        reads.append(rows)
        if len(reads) == 1:
            # The idle claim has read an empty FIFO. Input commits and wakes the session before the
            # claim's write: the wake is consumed there, and the write's head check asks for a re-read.
            assert not rows
            self.admit(epoch=authority.epoch, principal_id='human', session_id='s', request_id='late',
                       payload={'text': 'late'})
            loop.call_soon_threadsafe(authority._schedule, REF)
        return rows
    monkeypatch.setattr(SQLiteAdmissionRepository, 'list', read_then_input_arrives)
    with db:
        authority._schedule(REF)
        drain = live.task
        await asyncio.wait_for(drain, 30)
        assert live.task is drain, 'the wake started a second drain beside the running one'
        assert ran == ['late'], 'input that landed during the claim read was lost or ran twice'
        assert _ledger(authority.persistence) == [('late', 'terminal', 'completed')]
    _assert_each_claim_published_its_running_snapshot(seen, ['late'])
    assert live.rescan is False


@pytest.mark.asyncio
@pytest.mark.parametrize('hold_queue', [False, True], ids=['send-now-stop', 'stop-holds-queue'])
async def test_a_stop_with_a_queued_follow_up_runs_each_turn_exactly_once(tmp_path, monkeypatch, hold_queue):
    db, authority = _authority(tmp_path, monkeypatch)
    interactive(authority.persistence)
    live = authority.sessions['s']
    turn, conn, seen = StoppableTurn(monkeypatch), _connection(authority), _watch(live)
    entered, release = asyncio.Event(), asyncio.Event()
    cleanup = session_ancillary.stop_session_processes

    async def slow_cleanup(owner, ref, agent=None):
        # Only the Stop's own process kill waits; the drain's turn-boundary kill runs straight through.
        if not entered.is_set():
            entered.set()
            await release.wait()
        await cleanup(owner, ref, agent)
    monkeypatch.setattr(session_ancillary, 'stop_session_processes', slow_cleanup)
    with db:
        await _submit(authority, 'running')
        await asyncio.wait_for(turn.claimed.wait(), 30)
        await _submit(authority, 'follow-up')  # the pending wake the stopped turn's drain must not lose
        generation = authority._handle(REF).execution_generation
        stop = asyncio.create_task(_call(conn, 'session.interrupt', execution_generation=generation,
                                         **({'hold_queue': True} if hold_queue else {})))
        try:
            await asyncio.wait_for(entered.wait(), 30)
            # The Stop is still killing processes. The stopped turn unwinds and its drain goes on.
            await _settled(authority)
            assert not stop.done()
            assert turn.ran == (['running'] if hold_queue else ['running', 'follow-up'])
        finally:
            release.set()
            stopped = await asyncio.wait_for(stop, 30)
        assert 'error' not in stopped, stopped
        if hold_queue:
            assert ('follow-up', 'queued', None) in _ledger(authority.persistence)
            resumed = await _call(conn, 'prompt.resume_queue')
            assert 'error' not in resumed, resumed
        await _settled(authority)
        assert turn.ran == ['running', 'follow-up'], 'a turn was lost or ran twice around the Stop'
        assert [(request, status) for request, status, _outcome in _ledger(authority.persistence)] == [
            ('running', 'terminal'), ('follow-up', 'terminal')]
    _assert_each_claim_published_its_running_snapshot(seen, ['running', 'follow-up'])
    assert live.rescan is False
