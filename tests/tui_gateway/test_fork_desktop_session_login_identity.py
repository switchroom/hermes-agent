"""Fork regression: the session variables a Desktop turn binds are upstream's.

``_set_session_context`` labels a local session by ``HERMES_SESSION_SOURCE`` only and leaves
``HERMES_SESSION_PLATFORM`` empty, as upstream does: every reader of the platform label (skill
filters, background-process routing, the plugin surface) is written against that contract. This
pins both labels and the stock key/id projection, for a signed-in socket and an anonymous one.
"""

from __future__ import annotations

from tests.gateway.fixtures.storage_handles import storage_handle
from tui_gateway import server
from tui_gateway.transport import bind_transport, reset_transport


class _LoginSocket:
    """A live Desktop WS peer carrying the identity the upgrade auth minted."""

    def __init__(self, user_id="alice", provider="basic"):
        self.auth_identity = {"provider": provider, "user_id": user_id}

    def write(self, frame):
        return True


class _AnonymousSocket:
    """A peer with no login behind it (stdio, legacy token, auth disabled)."""

    def write(self, frame):
        return True


def _create_desktop_session(transport, tmp_path) -> tuple[str, str]:
    """``session.create`` as the Desktop client sends it; returns (sid, stored key)."""
    token = bind_transport(transport)
    try:
        resp = server.handle_request({
            "id": "1", "method": "session.create",
            "params": {"cols": 80, "source": "desktop", "cwd": str(tmp_path)},
        })
        return resp["result"]["session_id"], resp["result"]["stored_session_id"]
    finally:
        reset_transport(token)


def test_desktop_turn_binds_stock_labels_key_and_ids(monkeypatch, tmp_path):
    from gateway.session_context import get_session_env

    db = storage_handle(tmp_path)
    monkeypatch.setattr(server, "_get_db", lambda: db)
    monkeypatch.setattr(server, "_resolve_model", lambda: "test-model")
    monkeypatch.setattr(server, "_start_agent_build", lambda *a, **k: None)
    for peer in (_LoginSocket(), _AnonymousSocket()):
        sid, key = _create_desktop_session(peer, tmp_path)
        try:
            tokens = server._set_session_context(key, ui_session_id=sid)
            try:
                assert get_session_env("HERMES_SESSION_PLATFORM") == ""
                assert get_session_env("HERMES_SESSION_SOURCE") == "desktop"
                assert get_session_env("HERMES_SESSION_KEY") == key
                assert get_session_env("HERMES_SESSION_ID") == key
                assert get_session_env("HERMES_UI_SESSION_ID") == sid
            finally:
                server._clear_session_context(tokens)
        finally:
            server._sessions.pop(sid, None)
