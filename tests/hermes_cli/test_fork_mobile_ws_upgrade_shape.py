"""Fork regression: native ``/api/ws`` admits Hermes Mobile's real upgrade shape.

Hermes Mobile (Nous sign-in) opens the gateway socket with its one-use ticket sent
twice, as the ``hermes-gateway-ticket.<t>`` subprotocol and as ``?ticket=``, plus its
access token as ``?token=``. Fork-only credential-shape checks refused exactly that
upgrade on the live fleet (2026-12-20). This pins native acceptance so a future sync
cannot silently lock the phone out again.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hermes_cli import web_server
import hermes_cli.web_server_chat as _web_server_chat
from hermes_cli.dashboard_auth import clear_providers, register_provider
from hermes_cli.dashboard_auth.ws_tickets import _reset_for_tests, mint_ticket
from hermes_cli.web_session_sockets import GATEWAY_SOCKET
from tests.hermes_cli.conftest_dashboard_auth import StubAuthProvider


@pytest.fixture
def gated(monkeypatch):
    _reset_for_tests()
    clear_providers()
    register_provider(StubAuthProvider())
    monkeypatch.setattr(web_server.app.state, "auth_required", True, raising=False)
    yield
    clear_providers()
    _reset_for_tests()


def _mobile_upgrade(ticket: str) -> SimpleNamespace:
    from starlette.datastructures import QueryParams

    protocols = (
        _web_server_chat._GATEWAY_WS_PROTOCOL,
        f"{_web_server_chat._GATEWAY_WS_TICKET_PROTOCOL_PREFIX}{ticket}",
    )
    return SimpleNamespace(
        query_params=QueryParams({"ticket": ticket, "token": "nous-access-token-riding-along"}),
        headers={"sec-websocket-protocol": ", ".join(protocols)},
        client=SimpleNamespace(host="100.64.0.7"),
        url=SimpleNamespace(path="/api/ws"),
    )


def test_hermes_mobile_upgrade_shape_is_admitted_once(gated):
    ticket = mint_ticket(user_id="nous-subject", provider="nous")

    first = _mobile_upgrade(ticket)
    assert _web_server_chat._ws_auth_reason(first, socket=GATEWAY_SOCKET) == (None, "ticket-subprotocol")
    assert first._hermes_auth_identity == {"user_id": "nous-subject", "provider": "nous"}
    assert first._hermes_ws_subprotocol == _web_server_chat._GATEWAY_WS_PROTOCOL

    # One-use: replaying the same upgrade is refused, and the riding ?token= does not rescue it.
    assert _web_server_chat._ws_auth_ok(_mobile_upgrade(ticket), socket=GATEWAY_SOCKET) is False
