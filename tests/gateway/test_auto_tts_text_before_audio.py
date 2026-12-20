"""The text reply to a voice note is sent before its voice reply is synthesized.

The base adapter's auto-TTS used to synthesize and upload the audio first and send the text
afterwards, so on every voice-note turn the finished reply waited for the speech engine and the
audio upload. The text now goes out first and the audio follows. The one exception is a reply that
rides on the audio as its caption (Telegram, up to 1024 code points): it is a single message, so
the audio is still played first and no separate text is sent.

A voice reply is best-effort either way: an upload that raises must not fail the turn or cost it
the text reply.
"""

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.platforms.event import MessageEvent, MessageType
from gateway.session import SessionSource, build_session_key

SHORT_REPLY = "reply text"
LONG_REPLY = " ".join(["word"] * 300)  # 1499 code points: over Telegram's 1024 caption cap


class _Adapter(BasePlatformAdapter):
    """Records, in order, every step of the delivery a chat would observe."""

    def __init__(self, platform: Platform, steps: list):
        super().__init__(PlatformConfig(enabled=True, token="fake-token"), platform)
        self.steps = steps
        self.fail_audio = False

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        return True

    async def disconnect(self) -> None:
        return None

    async def send(self, chat_id, content, reply_to=None, metadata=None) -> SendResult:
        self.steps.append(("text", content))
        return SendResult(success=True, message_id="1")

    async def play_tts(self, chat_id, audio_path, **kwargs) -> SendResult:
        self.steps.append(("audio", kwargs.get("caption")))
        if self.fail_audio:
            raise RuntimeError("upload failed")
        return SendResult(success=True, message_id="tts-1")

    async def send_typing(self, chat_id: str, metadata=None) -> None:
        return None

    async def stop_typing(self, chat_id: str, metadata=None) -> None:
        return None

    async def get_chat_info(self, chat_id: str):
        return {"id": chat_id}


async def _voice_note_turn(platform: Platform, reply: str, *, fail_audio: bool = False):
    """Run one voice-note turn answered with ``reply``; return (delivery steps, synthesized files)."""
    steps, synthesized = [], []
    adapter = _Adapter(platform, steps)
    adapter.fail_audio = fail_audio
    adapter._should_auto_tts_for_chat = lambda _chat_id: True
    adapter.set_message_handler(lambda _event: asyncio.sleep(0, result=reply))
    event = MessageEvent(
        text="hello", message_type=MessageType.VOICE, message_id="voice-1",
        source=SessionSource(platform=platform, chat_id="42", chat_type="dm"))

    def fake_tts(*, text, output_path=None):
        steps.append(("synthesize", None))
        Path(output_path).parent.mkdir(parents=True, exist_ok=True)
        Path(output_path).write_bytes(b"audio")
        synthesized.append(Path(output_path))
        return json.dumps({"success": True, "file_path": output_path})

    with patch("tools.tts_tool.check_tts_requirements", return_value=True), \
            patch("tools.tts_tool.text_to_speech_tool", side_effect=fake_tts):
        await adapter._process_message_background(event, build_session_key(event.source))
    return steps, synthesized


@pytest.mark.asyncio
@pytest.mark.parametrize("platform, reply", [
    (Platform.SLACK, SHORT_REPLY),
    (Platform.DISCORD, SHORT_REPLY),
    (Platform.TELEGRAM, LONG_REPLY),  # too long for a caption, so nothing ties the text to the audio
], ids=["slack", "discord", "telegram_over_caption_cap"])
async def test_text_reply_is_sent_before_the_voice_reply_is_synthesized(platform, reply):
    steps, synthesized = await _voice_note_turn(platform, reply)

    assert steps == [("text", reply), ("synthesize", None), ("audio", None)]
    assert synthesized and not any(path.exists() for path in synthesized)


@pytest.mark.asyncio
async def test_telegram_reply_that_fits_a_caption_rides_on_the_audio():
    steps, synthesized = await _voice_note_turn(Platform.TELEGRAM, SHORT_REPLY)

    # One message: the audio carries the text, and no second copy of the text follows it.
    assert steps == [("synthesize", None), ("audio", SHORT_REPLY)]
    assert synthesized and not any(path.exists() for path in synthesized)


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", [Platform.SLACK, Platform.TELEGRAM], ids=["text_first", "caption_first"])
async def test_voice_upload_that_raises_costs_the_turn_nothing_but_the_audio(platform):
    steps, synthesized = await _voice_note_turn(platform, SHORT_REPLY, fail_audio=True)

    # The text reply goes out exactly once and no turn-error notice follows the failed upload.
    assert [content for kind, content in steps if kind == "text"] == [SHORT_REPLY]
    assert synthesized and not any(path.exists() for path in synthesized)
