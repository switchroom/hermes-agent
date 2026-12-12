"""Tests for Slack Block Kit interactive clarify buttons.

Mirrors test_slack_approval_buttons.py (harness) and
test_telegram_clarify_buttons.py (semantics) for the ``send_clarify`` override
and the indexed ``hermes_clarify_choice_<idx>`` /
``hermes_clarify_other`` action dispatch.
"""

import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

# ---------------------------------------------------------------------------
# Ensure the repo root is importable
# ---------------------------------------------------------------------------
_repo = str(Path(__file__).resolve().parents[3])
if _repo not in sys.path:
    sys.path.insert(0, _repo)


# ---------------------------------------------------------------------------
# Minimal Slack SDK mock so SlackAdapter can be imported (mirrors
# test_slack_approval_buttons.py)
# ---------------------------------------------------------------------------
def _ensure_slack_mock():
    if "slack_bolt" in sys.modules:
        return
    slack_bolt = MagicMock()
    slack_bolt.async_app.AsyncApp = MagicMock
    sys.modules["slack_bolt"] = slack_bolt
    sys.modules["slack_bolt.async_app"] = slack_bolt.async_app
    handler_mod = MagicMock()
    handler_mod.AsyncSocketModeHandler = MagicMock
    sys.modules["slack_bolt.adapter"] = MagicMock()
    sys.modules["slack_bolt.adapter.socket_mode"] = MagicMock()
    sys.modules["slack_bolt.adapter.socket_mode.async_handler"] = handler_mod
    sdk_mod = MagicMock()
    sdk_mod.web = MagicMock()
    sdk_mod.web.async_client = MagicMock()
    sdk_mod.web.async_client.AsyncWebClient = MagicMock
    sys.modules["slack_sdk"] = sdk_mod
    sys.modules["slack_sdk.web"] = sdk_mod.web
    sys.modules["slack_sdk.web.async_client"] = sdk_mod.web.async_client


_ensure_slack_mock()

from plugins.platforms.slack.adapter import SlackAdapter
from gateway.config import PlatformConfig


def _make_adapter():
    config = PlatformConfig(enabled=True, token="xoxb-test-token")
    adapter = SlackAdapter(config)
    adapter._app = MagicMock()
    adapter._bot_user_id = "U_BOT"
    adapter._team_clients = {"T1": AsyncMock()}
    adapter._team_bot_user_ids = {"T1": "U_BOT"}
    adapter._channel_team = {"C1": "T1"}
    return adapter


class _AuthRunner:
    def __init__(self, auth_fn=None):
        self._auth_fn = auth_fn or (lambda _source: True)

    async def handle(self, event):
        return None

    def _is_user_authorized(self, source):
        return self._auth_fn(source)


def _attach_auth_runner(adapter, auth_fn=None):
    adapter.set_message_handler(_AuthRunner(auth_fn=auth_fn).handle)


def _clear_clarify_state():
    from approval import clarify_gateway as cm
    with cm._lock:
        cm._entries.clear()
        cm._session_index.clear()


# ===========================================================================
# send_clarify — Block Kit render (a)
# ===========================================================================

class TestSlackSendClarify:
    def setup_method(self):
        _clear_clarify_state()





    @pytest.mark.asyncio
    async def test_prompt_section_expands_and_many_options_chunk_into_actions(self):
        """The prompt section opts out of Slack's "see more" collapse; more options than one
        actions block holds (5) spill into further blocks with unique ids, and a blank option
        gets the localized positional label."""
        adapter = _make_adapter()
        mock_client = adapter._team_clients["T1"]
        mock_client.chat_postMessage = AsyncMock(return_value={"ts": "7.7"})
        choices = ["a", "b", "", "d", "e", "f", "g"]

        await adapter.send_clarify(
            chat_id="C1", question="Pick", choices=choices, clarify_id="cid7", session_key="sk7")

        blocks = mock_client.chat_postMessage.call_args[1]["blocks"]
        assert blocks[0]["type"] == "section" and blocks[0]["expand"] is True
        actions = [b for b in blocks if b["type"] == "actions"]
        assert [len(b["elements"]) for b in actions] == [5, 3]
        elements = [e for b in actions for e in b["elements"]]
        assert [e["action_id"] for e in elements] == (
            [f"hermes_clarify_choice_{i}" for i in range(7)] + ["hermes_clarify_other"])
        labels = [e["text"]["text"] for e in elements]
        assert labels[:2] == ["a", "b"] and labels[3:7] == ["d", "e", "f", "g"]
        assert labels[2] and labels[2] != ""  # i18n option_n fallback, not an empty button
        assert "3" in labels[2]




# ===========================================================================
# _handle_clarify_action — choice click resolves (b)
# ===========================================================================



# ===========================================================================
# _handle_clarify_action — "Other" → text-capture → typed reply (c)
# ===========================================================================



# ===========================================================================
# Base text-fallback unchanged for platforms without an override (e)
# ===========================================================================

