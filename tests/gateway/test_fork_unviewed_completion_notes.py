"""An unviewed local completion becomes a note through the gateway FIFO, never a lost or early one.

Regression for the #134889 LC-7 review. The completion is admitted durably like any producer input (a
coalesced batch is one admission, found by any of its identities); when that admission comes up for
execution with no viewer attached, the executor writes the note (no model call) and settles the
admission. Busy sessions, queue order, owner restarts and lost acknowledgements are the admission
contract's, not a retry budget's.
"""
import pytest

from tests.gateway.test_completion_admission import pending
from tests.gateway.test_session_end_delegations import _PROCESS, _admissions, _deliver, _local, _notes
from agent.subagents import background as delegation
from gateway.session_authority import admission_row
from persistence_assembly import close_stores_under
from tests.fixtures.storage_read import session_row, transcript_rows
from tests.fixtures.storage_seed import seed_session


@pytest.fixture(autouse=True)
def _no_delegations():
    delegation._reset_for_tests()
    yield
    delegation._reset_for_tests()


def _human(authority, ref, request_id, text):
    return admission_row(authority.persistence.admissions.admit(
        epoch=authority.epoch, principal_id='test-owner', session_id=ref.session_id, request_id=request_id,
        payload={'text': text})[0])


def _turns(runner, authority, target, marker='RESULT_'):
    """Record every turn the drain runs, with the notes the transcript held when it started."""
    seen = []

    async def handle(event):
        seen.append((event.text, len(_texts(authority, target, marker))))
        return 'ok'
    runner._handle_message = handle
    return seen


def _texts(authority, target, marker):
    return [m for m in transcript_rows(authority.persistence, target) if marker in str(m.get('content'))]


def _target(runner, authority, ref):
    return runner.session_store.lookup_by_session_key(authority.sessions[ref.session_id].route).session_id


def _process_event(authority, ref, target, name='proc_busy'):
    """What the process watcher hands ``_deliver_completion_notification`` for a pinned completion."""
    return {'type': 'completion', 'session_id': name, 'started_at': 1700000000.0, 'command': 'make',
            'exit_code': 0, 'output': f'RESULT_{name}', 'session_key': authority.sessions[ref.session_id].route,
            'parent_session_id': target}


@pytest.mark.asyncio
@pytest.mark.parametrize('unavailable', ['adapter', 'admission'])
async def test_owned_local_notification_refusal_is_retryable(tmp_path, monkeypatch, unavailable):
    from gateway.config import Platform
    from persistence.core.errors import AuthorityRefusal

    runner, authority, ref, _actor = await _local(tmp_path, monkeypatch)
    try:
        evt = _process_event(authority, ref, _target(runner, authority, ref))
        if unavailable == 'adapter':
            runner.adapters.pop(Platform.LOCAL)
        else:
            async def refuse(*args):
                raise AuthorityRefusal('storage_unavailable')
            monkeypatch.setattr(authority, 'admit_automation', refuse)
        assert await runner._deliver_completion_notification('[finished] RESULT_retry', evt) is False
        assert _admissions(authority, ref) == []
    finally:
        close_stores_under(authority.persistence.scope.profile_dir)


@pytest.mark.asyncio
async def test_orphan_local_watch_with_an_active_authority_is_terminal(tmp_path, monkeypatch):
    runner, authority, ref, _actor = await _local(tmp_path, monkeypatch)
    try:
        evt = {'type': 'watch_match', 'session_id': 'orphan-process',
               'session_key': 'linear:orphan', 'platform': 'local',
               'chat_type': 'dm', 'chat_id': 'linear:orphan'}
        assert await runner._inject_watch_notification('orphan watch', evt) is None
        assert _admissions(authority, ref) == []
    finally:
        close_stores_under(authority.persistence.scope.profile_dir)


@pytest.mark.asyncio
async def test_local_notification_never_uses_classic_admission_without_authority(tmp_path, monkeypatch):
    runner, authority, ref, _actor = await _local(tmp_path, monkeypatch)
    try:
        evt = _process_event(authority, ref, _target(runner, authority, ref))
        monkeypatch.setattr('gateway.session_authorities.active_authority', lambda runner: None)

        async def unexpected(*args):
            pytest.fail('local notification entered classic admission without an authority')
        monkeypatch.setattr('gateway.wake.admit_internal_event', unexpected)
        assert await runner._inject_watch_notification('[finished] RESULT_orphan', evt) is None
        assert _admissions(authority, ref) == []
    finally:
        close_stores_under(authority.persistence.scope.profile_dir)












async def _restart(tmp_path, monkeypatch, old):
    """A real owner restart over the same state.db: new runner, new epoch, local sessions recovered."""
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner
    from gateway.session_authority import initialize_session_authority
    from persistence_assembly import open_persistence, profile_scope
    home = old.persistence.scope.profile_dir
    close_stores_under(home)
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / 'sessions'))
    persistence = open_persistence(profile_scope(home=home))
    runner._session_db = persistence
    monkeypatch.setattr(GatewayRunner, 'persistence', persistence)
    authority = await initialize_session_authority(runner, profile_id='default', instance_id='lc7-restarted',
                                                   persistence=persistence)
    assert authority.epoch > old.epoch
    return runner, authority


def _delegation_note(authority, target, name):
    return [m for m in transcript_rows(authority.persistence, target) if name in str(m.get('content'))]








# Every last-viewer close a local client sends (``session.detach {end_reason}``): the classic CLI's exit,
# /new, /resume and /branch; Ink's /new or resume switch and its exit.
_CLOSES = ['cli_close', 'new_session', 'resumed_other', 'branched', 'tui_close', 'tui_shutdown']




def _compress(runner, authority, ref, parent, child):
    """A real compression rotation of the local conversation's physical transcript, route included."""
    from persistence.conversation.lineage import CompressionChild
    from persistence.conversation.messages import NewMessage
    db = authority.persistence
    assert db.coordination.try_acquire_compression_lock(session_id=parent, holder='lc7')
    try:
        db.lineage.publish_compression_child(parent, CompressionChild(session_id=child, source='cli'),
                                             [NewMessage.from_live({'role': 'user', 'content': 'SUMMARY'})],
                                             compression_lock_holder='lc7')
    finally:
        db.coordination.release_compression_lock(session_id=parent, holder='lc7')
    assert runner.session_store.advance_compression_session(authority.sessions[ref.session_id].route, parent, child)






