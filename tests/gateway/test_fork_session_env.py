import asyncio
import os
from datetime import datetime

import pytest

from gateway.config import GatewayConfig, Platform
from gateway.platforms.event import MessageEvent
from gateway.run import GatewayRunner
from gateway.session import SessionContext, SessionEntry, SessionSource, build_session_context
from gateway.session_context import (
    get_session_env,
    set_session_vars,
    clear_session_vars,
    reset_session_vars,
    _VAR_MAP,
    _UNSET,
)


@pytest.fixture(autouse=True)
def _reset_contextvars():
    """Reset all session contextvars to _UNSET between tests.

    In production each asyncio.Task gets a fresh context copy where the
    defaults are _UNSET.  In tests all functions share the same thread
    context, so a clear_session_vars() from test A (which sets vars to "")
    would leak into test B.  This fixture ensures each test starts clean.
    """
    yield
    for var in _VAR_MAP.values():
        # Can't use var.reset() without a token; just set back to sentinel.
        var.set(_UNSET)


def test_multiplex_default_profile_is_bound_from_resolved_identity(monkeypatch):
    """A multiplexed primary source keeps profile=None on the wire but tools need its identity."""
    from pathlib import Path

    from gateway.session_identity import resolve_identity

    runner = object.__new__(GatewayRunner)
    runner.config = GatewayConfig(multiplex_profiles=True)
    runner._primary_profile_name = "default"
    runner._active_profile_name = lambda: "default"
    runner._transport_owner = lambda _source: (None, None)
    runner._profile_name_for_source = lambda _source: None

    source = SessionSource(platform=Platform.TELEGRAM, chat_id="chat-1")
    identity = resolve_identity(
        source, runner=runner, primary_home=Path("/safe/default-home")
    )
    context = SessionContext(source=source, connected_platforms=[], home_channels={})

    assert identity.runtime_profile == "default"
    assert source.profile is None  # serialized primary identity remains unchanged
    tokens = runner._set_session_env(context)
    try:
        assert get_session_env("HERMES_SESSION_PROFILE") == "default"
    finally:
        runner._clear_session_env(tokens)




def test_set_session_env_exports_durable_session_id():
    """Gateway child tools receive the durable identity of the owning turn."""
    runner = object.__new__(GatewayRunner)
    source = SessionSource(
        platform=Platform.SLACK,
        chat_id="C123",
        chat_type="group",
    )
    context = build_session_context(
        source,
        GatewayConfig(),
        SessionEntry(
            session_key="agent:main:slack:group:C123",
            session_id="session-main-123",
            created_at=datetime.now(),
            updated_at=datetime.now(),
        ),
    )

    tokens = runner._set_session_env(context)
    try:
        assert get_session_env("HERMES_SESSION_ID") == "session-main-123"
    finally:
        runner._clear_session_env(tokens)



def test_set_session_env_uses_launch_profile_after_environment_mutation(monkeypatch):
    """A dedicated gateway retains its validated launch identity per turn."""
    monkeypatch.setenv("HERMES_PROFILE", "OverLord")
    monkeypatch.delenv("HERMES_AGENT_PROFILE", raising=False)
    runner = GatewayRunner(GatewayConfig(multiplex_profiles=False))
    source = SessionSource(
        platform=Platform.TELEGRAM,
        chat_id="8248703757",
        chat_type="dm",
        user_id="8248703757",
    )
    context = SessionContext(source=source, connected_platforms=[], home_channels={})
    monkeypatch.setenv("HERMES_PROFILE", "rebound")

    tokens = runner._set_session_env(context)
    try:
        assert get_session_env("HERMES_SESSION_PROFILE") == "overlord"
    finally:
        runner._clear_session_env(tokens)


def test_set_session_env_drops_invalid_launch_profile_instead_of_legacy_fallback(
    monkeypatch,
):
    """An invalid primary launch identity fails closed before tool export."""
    monkeypatch.setenv("HERMES_PROFILE", "../outside")
    monkeypatch.setenv("HERMES_AGENT_PROFILE", "legacy")
    runner = GatewayRunner(GatewayConfig(multiplex_profiles=False))
    source = SessionSource(platform=Platform.SLACK, chat_id="C123", chat_type="group")
    context = SessionContext(source=source, connected_platforms=[], home_channels={})

    tokens = runner._set_session_env(context)
    try:
        assert get_session_env("HERMES_SESSION_PROFILE") == ""
    finally:
        runner._clear_session_env(tokens)


def test_set_session_env_prefers_routed_profile_over_launch_identity(monkeypatch):
    """An explicit profile route is authoritative over gateway execution identity."""
    monkeypatch.setenv("HERMES_PROFILE", "overlord")
    runner = GatewayRunner(GatewayConfig(multiplex_profiles=False))
    source = SessionSource(
        platform=Platform.SLACK,
        chat_id="C123",
        chat_type="group",
        profile="routed",
    )
    context = SessionContext(source=source, connected_platforms=[], home_channels={})

    tokens = runner._set_session_env(context)
    try:
        assert get_session_env("HERMES_SESSION_PROFILE") == "routed"
    finally:
        runner._clear_session_env(tokens)


def test_set_session_env_does_not_guess_profile_in_multiplex_mode(monkeypatch):
    """A missing multiplex route fails closed instead of borrowing process profile."""
    monkeypatch.setenv("HERMES_PROFILE", "overlord")
    monkeypatch.delenv("HERMES_AGENT_PROFILE", raising=False)
    runner = GatewayRunner(GatewayConfig(multiplex_profiles=True))
    source = SessionSource(
        platform=Platform.SLACK,
        chat_id="D123",
        chat_type="dm",
        user_id="U123",
    )
    context = SessionContext(source=source, connected_platforms=[], home_channels={})

    tokens = runner._set_session_env(context)
    try:
        assert get_session_env("HERMES_SESSION_PROFILE") == ""
    finally:
        runner._clear_session_env(tokens)








# ---------------------------------------------------------------------------
# SESSION_KEY contextvars tests
# ---------------------------------------------------------------------------





















