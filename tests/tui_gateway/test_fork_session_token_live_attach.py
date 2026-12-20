"""Fork regression: the deployment session token is not a ticketed live-session owner.

Desktop's token mode opens ``/api/ws`` with the deployment session token, which the native
``session-token`` provider stamps as ``("session-token", "deployment-token")``. That shared
operator credential must not become a browser-control subject, nor be refused (4013) when it
attaches to a live chat another ticket opened.
"""

from __future__ import annotations

from types import SimpleNamespace

from tui_gateway import server
from tui_gateway.browser_handoff_identity import browser_handoff_identity

_DEPLOYMENT_TOKEN = {"user_id": "deployment-token", "provider": "session-token"}


def test_deployment_token_is_not_a_handoff_subject():
    assert browser_handoff_identity(_DEPLOYMENT_TOKEN) is None


def test_session_token_socket_attaches_to_a_live_chat_another_ticket_created():
    session = {"transport_owner": ("nous", "phone-subject")}
    desktop = SimpleNamespace(auth_identity=dict(_DEPLOYMENT_TOKEN))
    assert server._session_attachment_error("rid-1", session, desktop) is None
