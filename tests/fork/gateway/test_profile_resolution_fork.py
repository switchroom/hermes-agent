"""Tests for GatewayRunner._resolve_profile_home_for_source — profile resolution logic."""

import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from gateway.session import SessionSource, build_session_key
from gateway.run import GatewayRunner
from gateway.profile_routing import ProfileRoute, ProfileRouteRejected
from gateway.config import GatewayConfig, Platform
from gateway.platforms.base import BasePlatformAdapter
from gateway.platforms.event import MessageEvent


@pytest.fixture
def mock_runner():
    """Create a minimal mock GatewayRunner with the methods we need."""
    runner = MagicMock(spec=GatewayRunner)
    runner.config = MagicMock(profile_routes=[], _runtime_profile_homes=None)
    # Bind the actual methods to the mock
    runner._profile_name_for_source = GatewayRunner._profile_name_for_source.__get__(runner)
    runner._resolve_profile_home_for_source = GatewayRunner._resolve_profile_home_for_source.__get__(runner)
    # _handle_message's ingress gates (profile route rejection) live in this helper.
    runner._hm_admit_event = GatewayRunner._hm_admit_event.__get__(runner)
    # The identity seam the gate canonicalizes through; a hand-built source has no transport owner.
    runner._canonicalize = GatewayRunner._canonicalize.__get__(runner)
    runner._transport_owner = lambda _source: None
    runner._primary_profile_name = "default"
    return runner


@pytest.fixture
def discord_source():
    """Create a basic Discord SessionSource for testing."""
    return SessionSource(
        platform=MagicMock(value="discord"),
        chat_id="123456",
        guild_id="789",
        thread_id=None,
        parent_chat_id=None,
    )


@pytest.fixture
def telegram_source():
    """Create a basic Telegram SessionSource for testing.

    Telegram (like Slack/Feishu/etc.) has no ``guild_id`` — only ``chat_id``.
    Used to prove profile routing is platform-generic, not Discord-only.
    """
    return SessionSource(
        platform=MagicMock(value="telegram"),
        chat_id="-1001234567890",
        guild_id=None,
        thread_id=None,
        parent_chat_id=None,
    )


    
    
    


class TestRuntimeProfileAlias:
    """Container profile names can name the current custom HERMES_HOME."""

    def test_runtime_profile_name_resolves_to_current_home_without_named_dir(
        self, mock_runner, discord_source, monkeypatch
    ):
        discord_source.profile = "klanker"
        monkeypatch.setenv("HERMES_PROFILE", "klanker")
        with patch("hermes_constants.get_hermes_home", return_value=Path("/opt/data")), \
             patch("hermes_cli.profiles.profile_exists", return_value=False) as exists:
            assert mock_runner._resolve_profile_home_for_source(discord_source) == Path("/opt/data")
        exists.assert_not_called()


    
    
    


    


    






# A concrete adapter we can instantiate without the full platform stack.
# ``build_source`` only reads ``self.platform`` and ``self.gateway_runner``, so a
# bare instance with those two attrs exercises the real BasePlatformAdapter
# method end-to-end. Clearing ``__abstractmethods__`` lets ``__new__`` bypass
# the ABC instantiation guard without stubbing connect/send/get_chat_info/…
class _StubAdapter(BasePlatformAdapter):
    pass


_StubAdapter.__abstractmethods__ = frozenset()  # type: ignore[attr-defined]


def _stub_adapter(platform: Platform, runner) -> _StubAdapter:
    a = _StubAdapter.__new__(_StubAdapter)
    a.platform = platform
    a.gateway_runner = runner
    return a


class TestAdapterToSessionKeyIntegration:
    """Adapter -> ``source.profile`` -> session-key integration coverage.

    The review asked for integration coverage for Discord AND a non-Discord
    platform. These drive a concrete adapter's real ``build_source``
    (BasePlatformAdapter) with an injected ``gateway_runner``, assert the
    matched route's profile is stamped on the source, and that the resulting
    session key is profile-scoped (``agent:<profile>:...`` rather than the
    shared ``agent:main:...``). The Telegram case is the bug-#2 regression:
    pre-fix it never received ``gateway_runner`` and fell through to default.
    """

    @staticmethod
    def _routes():
        return [
            ProfileRoute(name="dc", platform="discord", profile="coder",
                         guild_id="111", chat_id="222"),
            ProfileRoute(name="tg", platform="telegram", profile="ops",
                         chat_id="-1001234567890"),
        ]


    def test_single_profile_runtime_does_not_stamp_source_profile(self, monkeypatch):
        """Execution identity is exported later, not repurposed for routing."""
        monkeypatch.setenv("HERMES_PROFILE", "overlord")
        monkeypatch.delenv("HERMES_AGENT_PROFILE", raising=False)
        runner = GatewayRunner(GatewayConfig(multiplex_profiles=False))
        adapter = _stub_adapter(Platform.SLACK, runner)

        source = adapter.build_source(chat_id="C123", chat_type="group")

        assert source.profile is None









