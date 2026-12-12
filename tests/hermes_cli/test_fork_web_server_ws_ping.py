"""Test that start_server configures ws-ping keepalive.

The server now uses uvicorn.Server directly (not uvicorn.run) so we stub
Config + Server + asyncio.run to capture kwargs without starting an event loop.
"""

import asyncio
import contextlib
import sys

import pytest
import uvicorn

from hermes_cli import web_server


def _stub_uvicorn(monkeypatch):
    """Replace uvicorn.Config/Server with fakes so start_server returns
    immediately.  Returns a dict with captured Config kwargs."""
    captured: dict = {}

    class _FakeConfig:
        loaded = True
        host = "127.0.0.1"
        port = 8000
        _loop_factory = None

        def __init__(self, *args, **kwargs):
            captured.update(kwargs)

        def load(self):
            pass

        def get_loop_factory(self):
            return self._loop_factory

        class lifespan_class:
            should_exit = False
            state: dict = {}

            def __init__(self, *a, **kw):
                pass

            async def startup(self):
                pass

            async def shutdown(self):
                pass

    class _FakeServer:
        should_exit = False
        started = True
        servers: list = []
        lifespan = None

        @staticmethod
        def capture_signals():
            return contextlib.nullcontext()

        async def startup(self, sockets=None):
            pass

        async def main_loop(self):
            pass

        async def shutdown(self, sockets=None):
            pass

    monkeypatch.setattr(uvicorn, "Config", _FakeConfig)
    monkeypatch.setattr(uvicorn, "Server", lambda config: _FakeServer())
    return captured


def test_start_server_disables_uvicorn_access_log_for_query_credentials(monkeypatch):
    captured = _stub_uvicorn(monkeypatch)
    web_server.start_server(host="127.0.0.1", port=0, open_browser=False)
    assert captured["access_log"] is False


# --------------------------------------------------------------------------------------
# Strike-policy wiring (#165247): the policy reaches uvicorn through each builder's ``ws=``.
#
# The strike behaviour lives in web_server_keepalive and is tested on the real transport in
# tests/tui_gateway/test_ws_keepalive_strikes.py; these tests own only the question the rest of
# the suite cannot answer: does a listener built by PRODUCTION code actually get the policy, or
# does it get uvicorn's single-strike default? Both arms pin that per builder, so deleting the
# ``ws=`` argument from either builder is red. The gate's own base resolution is forced so the
# verdict does not depend on which uvicorn the test runner happens to have installed.
# --------------------------------------------------------------------------------------

_DEFAULT_PING = {"dashboard": {"ws_ping_interval": 20.0, "ws_ping_timeout": 20.0}}
_TUNNEL_PING = {"dashboard": {"ws_ping_interval": 60.0, "ws_ping_timeout": 600.0}}


class _FakeSansioBase:
    """A sansio transport shaped like the one the strike policy extends (hooks present)."""

    def send_keepalive_ping(self): pass

    def keepalive_timeout(self): pass

    def handle_pong(self, event): pass


@contextlib.contextmanager
def _sansio_transport_available(monkeypatch):
    """Force the capability gate open: a 20/20 bind must produce the strike class, whatever
    uvicorn this runner installed (an older uvicorn's sansio has no keepalive to extend)."""
    from hermes_cli import web_server_keepalive as keepalive

    monkeypatch.setattr(keepalive, "_sansio_strike_base", lambda: _FakeSansioBase)
    monkeypatch.setattr(keepalive, "_STRIKE_PROTOCOLS", {})
    yield _FakeSansioBase


# --------------------------------------------------------------------------------------
# #88617: a 0.0.0.0 bind that only local clients reach can turn the server ping off from
# config.yaml (``dashboard.ws_ping_interval: null`` or ``0``, same for ``ws_ping_timeout``).
# Both builders read the setting through one shared parser, so they cannot drift.
# --------------------------------------------------------------------------------------

_PING_OFF_CONFIGS = [
    pytest.param({"ws_ping_interval": None}, id="interval-null"),
    pytest.param({"ws_ping_interval": 0}, id="interval-zero"),
    pytest.param({"ws_ping_timeout": None}, id="timeout-null"),
    pytest.param({"ws_ping_timeout": 0}, id="timeout-zero"),
    pytest.param({"ws_ping_interval": 0.0, "ws_ping_timeout": None}, id="both-off"),
]


def _dashboard_builder(monkeypatch, dash: dict):
    from hermes_cli import web_server as ws_mod

    monkeypatch.setattr(ws_mod.app.state, "auth_required", False, raising=False)
    monkeypatch.setattr(ws_mod, "load_config", lambda: {"dashboard": dict(dash)})
    return lambda host: ws_mod._build_uvicorn_server(host, 0)[0]


def _gateway_builder(monkeypatch, dash: dict):
    from hermes_cli import config as config_mod
    from hermes_cli.web_server_lifecycle import build_listener_server

    monkeypatch.setattr(config_mod, "load_config", lambda: {"dashboard": dict(dash)})
    return lambda host: build_listener_server(lambda scope, receive, send: None, host, 0,
                                              auth_required=True)[0]


_BUILDERS = [pytest.param(_dashboard_builder, id="serve-dashboard"),
             pytest.param(_gateway_builder, id="gateway-listener")]


# --------------------------------------------------------------------------------------
# #164247 Hop 2: serve relays a socket to the LOCAL gateway over a loopback WebSocket. A gateway
# whose event loop is held by a long tool call must not get that relayed socket dropped after one
# missed pong; a dead local gateway still ends the TCP connection with FIN/RST.
# --------------------------------------------------------------------------------------

class _CapturedConnect:
    def __init__(self, subprotocol=None):
        self.kwargs: dict = {}
        self.subprotocol = subprotocol

    async def __call__(self, url, **kwargs):
        self.kwargs = kwargs
        return self


