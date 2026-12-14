"""A managed turn may miss a pre-send renewal, but cannot outlive its last confirmed lease."""

import time
from types import SimpleNamespace

import pytest

from agent import runtime_session_store as session_store
from agent.runtime_session_store import (
    RuntimeSessionStore,
    WorkerOwnerUnavailable,
    WorkerPersistenceError,
    WorkerReceiptTimeout,
)
from agent.turn_facade_lease import DurableTurnLease


@pytest.fixture
def worker(tmp_path):
    outcomes, calls, interrupts = [], [], []

    def owner(method, **params):
        calls.append((params['operation'], params['sequence']))
        result = outcomes.pop(0)
        if isinstance(result, Exception):
            raise result
        return {'value': result}

    store = RuntimeSessionStore(owner, {'session_id': 's'}, tmp_path / 'outbox')
    agent = SimpleNamespace(session_id='s', interrupt=lambda message, **kwargs: interrupts.append(message))
    lease = DurableTurnLease(agent, store, 's', 'holder', expires_at=time.time() + 200)
    lease.turn_active = True
    try:
        yield lease, store, outcomes, calls, interrupts
    finally:
        store._outbox_owner.close()  # failed renewals leave an unacknowledged journal


def test_owner_discovery_stall_preserves_renewal_and_next_write(worker):
    lease, store, outcomes, calls, interrupts = worker
    outcomes.extend([WorkerOwnerUnavailable('owner_unavailable'), True, 'user'])
    deadline = lease._authority_deadline
    assert lease.refresh_tick() is None
    assert lease._authority_deadline == deadline
    assert lease.refresh_tick() is None
    assert lease._authority_deadline > deadline
    assert not interrupts
    assert store.latest_conversation_role('s') == 'user'
    assert calls == [('turn.renew', 1), ('turn.renew', 1), ('session.tail_role', 2)]
    assert store.failure is None and not store.journal['pending']


@pytest.mark.parametrize('reason', ['deadline', 'lost', 'refused', 'timeout', 'stopped'])
def test_discovery_recovery_cannot_bypass_lease_fences(worker, monkeypatch, reason):
    lease, _store, outcomes, calls, interrupts = worker
    monkeypatch.setattr(session_store, 'RECEIPT_RECOVERY_S', 0)
    if reason == 'deadline':
        lease._authority_deadline = time.time() + lease.refresh_interval
        outcomes.append(WorkerOwnerUnavailable('owner_unavailable'))
    elif reason == 'refused':
        outcomes.append(WorkerPersistenceError('owner_unavailable'))
    elif reason == 'timeout':
        outcomes.append(WorkerReceiptTimeout('worker_receipt_timeout'))
    else:
        outcomes.extend([WorkerOwnerUnavailable('owner_unavailable'), False])
        assert lease.refresh_tick() is None
        if reason == 'stopped':
            lease.stop_refresher()
    deadline = lease._authority_deadline
    assert lease.refresh_tick() is False
    assert lease._authority_deadline == deadline
    assert len(calls) == (2 if reason == 'lost' else 1)
    assert len(interrupts) == (0 if reason == 'stopped' else 1)


def test_unavailable_redial_after_receipt_timeout_keeps_the_original_entry(worker, monkeypatch):
    lease, store, outcomes, calls, interrupts = worker
    # The first attempt may have committed. A second dial that fails before sending
    # must never make the first operation's sequence available to another writer.
    outcomes.extend([WorkerReceiptTimeout('worker_receipt_timeout'), WorkerOwnerUnavailable('owner_unavailable')])
    clock = SimpleNamespace(monotonic=lambda: (0, 75, 180)[len(calls)])
    monkeypatch.setattr(session_store, 'time', clock)
    assert lease.refresh_tick() is False
    assert len(interrupts) == 1
    assert calls == [('turn.renew', 1), ('turn.renew', 1)]
    with pytest.raises(WorkerPersistenceError, match='owner_unavailable'):
        store.latest_conversation_role('s')
    assert store.journal['pending'][0]['sequence'] == 1
