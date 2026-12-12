"""Fork-only assertions moved out of the upstream test module (FS-3c-4D)."""

import json

from tests.persistence_sqlite.workers._runtime_worker import worker as worker  # noqa: PLC0414


def test_rotation_never_turns_a_retired_managed_check_into_a_user_heartbeat(worker):
    # HF-803: a row saved by the retired house active-work check must not reach the child as active.
    persistence, store = worker
    meta = persistence.state_meta
    meta.set('heartbeat:owned', json.dumps({
        'prompt': 'check active work', 'interval_seconds': 180, 'status': 'active', 'origin': 'active-work',
        'work_fingerprint': 'fp-2', 'woken_fingerprint': 'fp-1', 'created_at': 5.0}))
    assert store.try_acquire_compression_lock('owned', 'compressor')
    store.publish_compression_child(parent_session_id='owned', child_session_id='child', source='cli',
        messages=[{'role': 'assistant', 'content': 'summary'}], compression_lock_holder='compressor')
    child = meta.get('heartbeat:child')
    assert child is None or json.loads(child)['status'] == 'cleared'
