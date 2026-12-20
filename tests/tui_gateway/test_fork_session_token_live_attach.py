"""Fork regression: the deployment session token is not a ticketed live-session owner.

Desktop's token mode opens ``/api/ws`` with the deployment session token, which the native
``session-token`` provider stamps as ``("session-token", "deployment-token")``. That shared
operator credential must not become a browser-control subject.
"""

from __future__ import annotations

from tui_gateway.browser_handoff_identity import browser_handoff_identity

_DEPLOYMENT_TOKEN = {"user_id": "deployment-token", "provider": "session-token"}


def test_deployment_token_is_not_a_handoff_subject():
    assert browser_handoff_identity(_DEPLOYMENT_TOKEN) is None

