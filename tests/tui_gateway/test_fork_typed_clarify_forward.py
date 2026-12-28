"""A Desktop send forwarded to the gateway owner never answers that owner's open question: the forwarder
carries only the text, so the owner cannot tell a hidden or queued note from typed words (HF-1002)."""
import uuid

import pytest

from approval import clarify_gateway
from persistence_assembly import open_persistence, profile_scope
from tui_gateway import server
from tests.fixtures.storage_seed import seed_session
from tests.tui_gateway.test_legacy_submit_forwards_to_owner import _legacy, _owner


@pytest.mark.parametrize("params", [{"display_kind": "hidden"}, {"queued": True}, {}])
def test_a_forwarded_send_queues_and_leaves_the_question_open(monkeypatch, tmp_path, params):
    db = open_persistence(profile_scope(home=tmp_path))
    sid, key, _turns, _emitted = _legacy(monkeypatch, db)
    question_key = uuid.uuid4().hex
    try:
        seed_session(db, key, "test")
        epoch = db.runtime.begin_epoch(instance_id="gateway")
        db.admissions.admit(epoch=epoch, principal_id="bot", session_id=key, request_id="dm-1",
                            payload={"text": "a message_agent DM"})
        claimed = db.admissions.claim(epoch=epoch, session_id=key)
        authority = _owner(monkeypatch, db, key, epoch)
        authority.executing[key] = claimed.generation
        entry = clarify_gateway.register(uuid.uuid4().hex[:10], question_key, "Pick", ["blue", "green"])
        authority.sessions[key].controls.register_clarify(key, claimed.generation, entry)

        reply = server.handle_request({"id": "p", "method": "prompt.submit",
                                       "params": {"session_id": sid, "text": "note", **params}})

        assert reply["result"]["status"] == "queued" and reply["result"]["forwarded"] is True, reply
        assert entry.response is None
        assert [r.status for r in db.admissions.list(session_id=key)] == ["started", "queued"]
    finally:
        clarify_gateway.clear_session(question_key)
        server._sessions.pop(sid, None)
        db.close()
