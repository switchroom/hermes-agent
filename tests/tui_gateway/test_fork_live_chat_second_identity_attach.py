"""Fork regression: a second sign-in may join and use a live chat, exactly as on native Hermes.

Native does not enforce live-session ownership. ``_attach_session_transport`` adds the new socket
beside the existing ones and ``_warn_foreign_login`` only logs when the attaching login differs
from the one the session was created with. The fork once refused these attaches with JSON-RPC
error 4013 ("session is owned by another authenticated subject"), which locked one operator out
of his own chat whenever he opened it from a client signed in a different way (phone login,
dashboard password, Desktop session token).

These cases drive the real ``session.create`` / ``session.activate`` / ``session.resume`` /
``prompt.submit`` handlers with sockets that carry different server-stamped identities.
"""

from __future__ import annotations

import logging

import pytest

from tests.gateway.fixtures.storage_handles import storage_handle
from tui_gateway import server
from tui_gateway.transport import bind_transport, reset_transport

_PHONE = {"provider": "nous", "user_id": "phone-subject"}
_DASHBOARD = {"provider": "basic", "user_id": "admin"}
_DESKTOP_TOKEN = {"provider": "session-token", "user_id": "deployment-token"}


class _Socket:
    """A live WebSocket peer; ``identity`` is what the upgrade auth stamped (None: no login)."""

    def __init__(self, identity=None):
        if identity is not None:
            self.auth_identity = dict(identity)

    def write(self, frame):
        return True


@pytest.fixture
def gateway(monkeypatch, tmp_path):
    db = storage_handle(tmp_path)
    monkeypatch.setattr(server, "_get_db", lambda: db)
    monkeypatch.setattr(server, "_resolve_model", lambda: "test-model")
    monkeypatch.setattr(server, "_start_agent_build", lambda *a, **k: None)
    with server._sessions_lock:
        baseline = set(server._sessions)
    yield tmp_path
    with server._sessions_lock:
        for sid in set(server._sessions) - baseline:
            server._sessions.pop(sid, None)


def _call(transport, method, params, request_id="1"):
    token = bind_transport(transport)
    try:
        return server.handle_request({"id": request_id, "method": method, "params": params})
    finally:
        reset_transport(token)


def _create(transport, tmp_path) -> tuple[str, str]:
    created = _call(transport, "session.create", {"cols": 80, "source": "desktop", "cwd": str(tmp_path)})
    return created["result"]["session_id"], created["result"]["stored_session_id"]


@pytest.mark.parametrize("second_identity", [_DASHBOARD, _DESKTOP_TOKEN, None],
                         ids=["dashboard-password", "desktop-session-token", "no-login"])
def test_second_identity_attaches_to_a_live_chat_another_login_created(gateway, second_identity):
    first = _Socket(_PHONE)
    sid, stored_id = _create(first, gateway)
    session = server._sessions[sid]

    second = _Socket(second_identity)
    for method, params in (
        ("session.activate", {"session_id": sid, "omit_messages": True}),
        ("session.resume", {"session_id": stored_id, "omit_messages": True}),
    ):
        reply = _call(second, method, params)
        assert "error" not in reply, f"{method} refused a second identity: {reply.get('error')}"
        assert "result" in reply

    # Both clients now watch the same live chat; the first one was not displaced.
    assert server._session_transport_contains(session, first)
    assert server._session_transport_contains(session, second)


def test_second_identity_can_send_into_the_live_chat(gateway, monkeypatch):
    first = _Socket(_PHONE)
    sid, _stored_id = _create(first, gateway)
    dispatched = []
    monkeypatch.setattr(server, "_run_after_agent_ready",
                        lambda _rid, turn_sid, _session, text, *_a, **_k: dispatched.append((turn_sid, text)))

    second = _Socket(_DASHBOARD)
    assert "error" not in _call(second, "session.activate", {"session_id": sid, "omit_messages": True})
    reply = _call(second, "prompt.submit", {"session_id": sid, "text": "hello from the second client"})

    assert "error" not in reply, f"prompt.submit refused a second identity: {reply.get('error')}"
    assert reply["result"]["status"] == "streaming"
    run_thread = server._sessions[sid].get("_run_thread")
    if run_thread is not None:
        run_thread.join(timeout=5)
    assert dispatched == [(sid, "hello from the second client")]


def test_native_only_logs_when_a_login_joins_a_chat_created_without_one(gateway, caplog):
    """Native's whole response to a differing login: one warning, and the chat keeps its creator's
    user id. No refusal."""
    sid, _stored_id = _create(_Socket(), gateway)
    session = server._sessions[sid]
    assert session["auth_user_id"] is None

    joining = _Socket(_DASHBOARD)
    with caplog.at_level(logging.WARNING):
        reply = _call(joining, "session.activate", {"session_id": sid, "omit_messages": True})

    assert "error" not in reply
    assert server._session_transport_contains(session, joining)
    assert session["auth_user_id"] is None
    warnings = [record.getMessage() for record in caplog.records
                if "keeps the user id" in record.getMessage()]
    assert len(warnings) == 1, caplog.text
    assert "a client logged in as" in warnings[0]
