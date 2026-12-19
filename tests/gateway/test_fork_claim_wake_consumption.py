"""The drain consumes its prior wake on the claim path and keeps a wake that lands during the attempt.

A wake (``rescan``) set before a claim attempt is spent by that attempt; one set while the attempt
runs (storage read, refusal handling) must survive it, so a refused head is re-evaluated once per
new event instead of pausing the FIFO behind a wake it never saw. Real SessionAuthority + state.db;
the claim reads pass through the real ``_claim_next``.
"""
import dataclasses
from types import SimpleNamespace

import pytest

from tests.fixtures.storage_seed import seed_session
from tests.gateway.fixtures.storage_handles import storage_handle


def _owner(tmp_path):
    from gateway.session_authority import LiveSession, SessionAuthority
    from gateway.session_contract import SessionRef
    db = storage_handle(tmp_path)
    seed_session(db, 's', 'cron')
    authority = SessionAuthority(SimpleNamespace(_draining=False, adapters={}), profile_id='p', instance_id='t',
                                 persistence=db, epoch=db.runtime.begin_epoch(instance_id='t'))
    live = authority.sessions['s'] = LiveSession(SimpleNamespace(platform=None, user_id='u'), 'route')
    return db, authority, live, SessionRef('p', 's')


@pytest.mark.asyncio
async def test_a_wake_from_before_the_attempt_is_consumed(tmp_path):
    db, authority, live, ref = _owner(tmp_path)
    live.rescan = True  # a wake the previous attempt already covered
    try:
        assert await authority._claim_with_retry(ref, live) == (None, None)
    finally:
        db.close()
    assert live.rescan is False, "an idle claim must not leave its prior wake set (the drain would spin)"


@pytest.mark.asyncio
async def test_a_wake_during_the_attempt_survives_and_asks_for_a_reread(tmp_path, monkeypatch):
    from persistence.sqlite.authority.admissions import SQLiteAdmissionRepository
    db, authority, live, ref = _owner(tmp_path)
    real = SQLiteAdmissionRepository.list

    def list_then_wake(*args, **kwargs):
        rows = real(*args, **kwargs)
        live.rescan = True  # input scheduled while the claim's read ran
        return rows
    monkeypatch.setattr(SQLiteAdmissionRepository, 'list', list_then_wake)
    try:
        assert await authority._claim_with_retry(ref, live) == (False, None)
    finally:
        db.close()
    assert live.rescan is True, "the wake that landed mid-attempt must not be consumed"


@pytest.mark.asyncio
@pytest.mark.parametrize('wake', [True, False], ids=['wake-during-refusal-rechecks', 'no-wake-pauses'])
async def test_a_refused_head_pauses_only_when_no_new_wake_arrived(tmp_path, monkeypatch, wake):
    from persistence.sqlite.authority.admissions import SQLiteAdmissionRepository
    db, authority, live, ref = _owner(tmp_path)
    row, _ = db.admissions.admit(epoch=authority.epoch, principal_id='u', session_id='s',
                                 request_id='r1', payload={'text': 'first'})
    real, calls = SQLiteAdmissionRepository.list, []

    def first_read_sees_a_lost_turn(*args, **kwargs):
        rows = real(*args, **kwargs)
        calls.append(rows)
        # The claim's read: a person's lost turn refuses the head. Without a wake that turn is still
        # ``unknown`` when the drain re-reads before pausing (it really is current), so every read
        # keeps showing it; with a wake only the first read does and the drain claims the head.
        if len(calls) == 1 or not wake:
            live.rescan = wake if len(calls) == 1 else live.rescan
            return [dataclasses.replace(record, status='unknown') for record in rows]
        return rows
    monkeypatch.setattr(SQLiteAdmissionRepository, 'list', first_read_sees_a_lost_turn)
    paused = []
    monkeypatch.setattr(authority, '_pause', lambda ref, reason: paused.append(reason))
    try:
        result = await authority._claim_with_retry(ref, live)
    finally:
        db.close()
    if wake:
        assert not paused and result[0]['admission_id'] == row.admission_id and result[0]['status'] == 'started'
    else:
        assert paused == ['unknown_execution'] and result is None
