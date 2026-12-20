"""Fork: a presented WebSocket ticket alone decides a gated ``/api/ws`` upgrade.

Hermes Mobile dials ``/api/ws`` with its one-use ticket and its sign-in access token together.
The ticket judges the upgrade: a valid ticket admits its own owner, and a ticket that fails is
refused even when a valid ``?token=`` rides along, so a reusable token can never rescue it.
"""

from __future__ import annotations

import time

import pytest

from hermes_cli import web_server
import hermes_cli.web_server_chat as _web_server_chat
from hermes_cli.dashboard_auth import clear_providers, register_provider
from hermes_cli.dashboard_auth.ws_tickets import _reset_for_tests, mint_ticket
from tests.hermes_cli.conftest_dashboard_auth import StubAuthProvider, _sign
from tests.hermes_cli.test_dashboard_auth_ws_auth import _fake_ws

_CONFIGURED = "test-configured-dashboard-token-0123456789abcdef"


@pytest.fixture(autouse=True)
def _gated(monkeypatch):
    """The gate ON with the stub provider, as a remote (non-loopback) bind sees it."""
    _reset_for_tests()
    clear_providers()
    register_provider(StubAuthProvider())
    monkeypatch.setattr(web_server.app.state, "bound_host", "fly-app.fly.dev", raising=False)
    monkeypatch.setattr(web_server.app.state, "bound_port", 443, raising=False)
    monkeypatch.setattr(web_server.app.state, "auth_required", True, raising=False)
    yield
    clear_providers()
    _reset_for_tests()


def _access_token(sub: str = "phone-user") -> str:
    return _sign({
        "sub": sub, "email": "user@example.test", "name": "Phone User",
        "org_id": "org-1", "exp": int(time.time()) + 3600,
    })


def test_query_ticket_with_session_token_admits_the_ticket_owner_once():
    ticket = mint_ticket(user_id="ticket-owner", provider="stub")
    ws = _fake_ws(query={"ticket": ticket, "token": _access_token()}, path="/api/ws")

    assert _web_server_chat._ws_auth_reason(ws) == (None, "ticket")
    assert ws._hermes_auth_identity == {"user_id": "ticket-owner", "provider": "stub"}
    replay = _fake_ws(query={"ticket": ticket, "token": _access_token()}, path="/api/ws")
    assert _web_server_chat._ws_auth_reason(replay) == ("ticket_invalid", "ticket")
    assert not hasattr(replay, "_hermes_auth_identity")


def test_subprotocol_ticket_with_session_token_admits_the_ticket_owner():
    ticket = mint_ticket(user_id="ticket-owner", provider="stub")
    ws = _fake_ws(
        query={"token": _access_token()}, path="/api/ws",
        protocols=("hermes-gateway-v1", f"hermes-gateway-ticket.{ticket}"),
    )

    assert _web_server_chat._ws_auth_reason(ws) == (None, "ticket-subprotocol")
    assert ws._hermes_auth_identity == {"user_id": "ticket-owner", "provider": "stub"}


def test_ticket_offered_as_subprotocol_and_query_admits_on_the_subprotocol_ticket():
    """Hermes Mobile sends its one-use ticket both ways, plus its token; native Hermes consumes
    the subprotocol ticket and ignores the query copy."""
    ticket = mint_ticket(user_id="ticket-owner", provider="stub")
    protocols = ("hermes-gateway-v1", f"hermes-gateway-ticket.{ticket}")
    ws = _fake_ws(query={"ticket": ticket, "token": _access_token()}, path="/api/ws", protocols=protocols)

    assert _web_server_chat._ws_auth_reason(ws) == (None, "ticket-subprotocol")
    assert ws._hermes_auth_identity == {"user_id": "ticket-owner", "provider": "stub"}
    assert ws._hermes_ws_subprotocol == _web_server_chat._GATEWAY_WS_PROTOCOL
    replay = _fake_ws(query={"ticket": ticket, "token": _access_token()}, path="/api/ws", protocols=protocols)
    assert _web_server_chat._ws_auth_reason(replay) == ("ticket_invalid", "ticket")
    assert not hasattr(replay, "_hermes_auth_identity")


def test_a_failed_subprotocol_ticket_is_not_rescued_by_a_valid_query_ticket():
    good = mint_ticket(user_id="ticket-owner", provider="stub")
    ws = _fake_ws(query={"ticket": good, "token": _access_token()}, path="/api/ws",
                  protocols=("hermes-gateway-v1", "hermes-gateway-ticket.not-a-minted-ticket"))

    assert _web_server_chat._ws_auth_reason(ws) == ("ticket_invalid", "ticket")
    assert not hasattr(ws, "_hermes_auth_identity")
    # The untouched query ticket was not consumed by the refused upgrade.
    assert _web_server_chat._ws_auth_reason(_fake_ws(query={"ticket": good}, path="/api/ws")) == (None, "ticket")


def test_valid_session_token_never_rescues_a_failed_ticket():
    ws = _fake_ws(query={"ticket": "not-a-minted-ticket", "token": _access_token()}, path="/api/ws")

    assert _web_server_chat._ws_auth_reason(ws) == ("ticket_invalid", "ticket")
    assert not hasattr(ws, "_hermes_auth_identity")


def test_empty_query_ticket_decides_and_refuses_beside_a_valid_token():
    ws = _fake_ws(query={"ticket": "", "token": _access_token()}, path="/api/ws")

    assert _web_server_chat._ws_auth_reason(ws) == ("ticket_invalid", "ticket")
    assert not hasattr(ws, "_hermes_auth_identity")


def test_ambiguous_credential_sets_are_refused_without_consuming_the_ticket():
    from starlette.datastructures import QueryParams
    from hermes_cli.dashboard_auth.ws_tickets import internal_ws_credential

    ticket = mint_ticket(user_id="ticket-owner", provider="stub")
    token = _access_token()
    ambiguous = (
        _fake_ws(query={}, path="/api/ws"),
        _fake_ws(query={}, path="/api/ws"),
        _fake_ws(query={"internal": internal_ws_credential(), "ticket": ticket}, path="/api/ws"),
    )
    ambiguous[0].query_params = QueryParams([("token", token), ("token", token)])
    ambiguous[1].query_params = QueryParams([("ticket", ticket), ("ticket", ticket)])
    for ws in ambiguous:
        assert _web_server_chat._ws_auth_reason(ws) == ("credential_conflict", "multiple")
        assert not hasattr(ws, "_hermes_auth_identity")
    assert _web_server_chat._ws_auth_reason(_fake_ws(query={"ticket": ticket}, path="/api/ws")) == (None, "ticket")


def test_configured_operator_token_never_rescues_a_failed_ticket(monkeypatch):
    monkeypatch.setattr(web_server, "_SESSION_TOKEN", _CONFIGURED)
    monkeypatch.setattr(web_server, "_SESSION_TOKEN_IS_EXPLICIT", True, raising=False)
    ws = _fake_ws(query={"ticket": "not-a-minted-ticket", "token": _CONFIGURED}, path="/api/ws")

    assert _web_server_chat._ws_auth_reason(ws) == ("ticket_invalid", "ticket")
    assert not hasattr(ws, "_hermes_auth_identity")
