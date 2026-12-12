"""Unit tests for the Slack Block Kit renderer (pure function, no adapter)."""

from plugins.platforms.slack.block_kit import (
    MAX_BLOCKS,
    MAX_SECTION_TEXT,
    render_blocks,
    sanitize_blocks,
)


def _types(blocks):
    return [b["type"] for b in blocks]


class TestRenderBlocksBasics:



    def test_paragraph_sections_expand_without_show_more(self):
        blocks = render_blocks("A regular reply paragraph")
        assert blocks == [
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": "A regular reply paragraph"},
                "expand": True,
            }
        ]


















