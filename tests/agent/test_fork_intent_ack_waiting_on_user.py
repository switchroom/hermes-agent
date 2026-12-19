"""Intent-ack / stall-guard nudges must not fire on replies that are finished or waiting.

With ``agent.intent_ack_continuation: true`` a chat reply that ends "tell me X and I'll do Y" matched
``I'll`` plus a stray substring marker and was re-prompted with a synthetic user-role "Continue now"
row (duplicate messages, #101868; the row read as the user's approval, #128987; queued async work
re-prompted, #149942; stall guard on "Next, I will wait for your decision", #124885).

Reply shapes below are paraphrased from real no-tool chat replies; no private names.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.agent_runtime_helpers import looks_like_codex_intermediate_ack, trailing_continue_intent
from agent.fork_intent_ack import has_pending_async_work, reply_waits_on_async_work, reply_waits_on_user


def _agent():
    return SimpleNamespace(
        _intent_ack_continuation=True, api_mode="anthropic_messages", model="claude-x",
        _strip_think_blocks=lambda c: c,
    )


def _ack(reply, user="please help"):
    return looks_like_codex_intermediate_ack(
        _agent(), user, reply, [{"role": "user", "content": user}], require_workspace=False,
    )


# ── replies that are complete or waiting: never nudged ──────────────────────

NOT_AN_ACK = [
    # word-boundary: "read" in bread, "test" in contest/latest handled by whole-word + governed matching
    "Here are four options: bread maker, coffee grinder, kettle, stand mixer. If useful, I'll provide a comparison table.",
    "Those are all the prizes in the contest. I'll put the full list in a table next.",
    "The migration is done: 3 tables updated, tests passed. I'll send the results when the nightly job ends.",
    # hand-back-to-user shapes (the bulk of real Claude chat replies)
    "Logged lunch as roughly 650 calories. Tell me what you had for dinner and I'll add it up.",
    "That's the plan. Send me the screenshot and I'll confirm which setting it is.",
    "I can run the check against the staging box. Say yes and I'll run it.",
    "Draft is above. Let me know if you want me to review the tone.",
    "I'll run it once you say go.",
    "I will inspect it first. Give me a clear go for that check, or steer the scope.",
    "Want me to look into the failing job? I'll check the logs if so.",
    "Once you confirm the date, I'll open the booking.",
    "Which of the two should I fix first? I'll start straight away.",
    # deferred / conditional follow-ups on an otherwise finished status report
    "Merged and rolled out. After the restart I'll check that the failure counts stay at zero.",
    "If a third batch hits, I'll find out what is triggering them.",
    "That covers it. I'll run the metrics again about a week after both changes are live.",
    # queued async work
    "Understood. I'll report back when the queued review completes.",
    "Kicked that off in the background. I'll summarize the results when it finishes.",
    "The PDFs are rendering; I'll send them when they're ready.",
]

REAL_ACKS = [
    "I'll check the logs now.",
    "Let me inspect the repository files first.",
    "I will start by running a health check command on the server to see its current status.",
    "Sure. I'll read the config and fix the typo in the header.",
    "Let me look into the failing job.",
    "I'll search the codebase for the helper and run the tests.",
    "Okay. I'll check the config and then fix the header.",
]


@pytest.mark.parametrize("reply", NOT_AN_ACK)
def test_finished_or_waiting_reply_is_not_an_ack(reply):
    assert not _ack(reply)


@pytest.mark.parametrize("reply", REAL_ACKS)
def test_genuine_announcement_still_continues(reply):
    assert _ack(reply)


def test_marker_must_be_a_whole_word_governed_by_the_future_lead():
    # "bread" alone no longer satisfies the action test, and "tests passed" in an earlier sentence
    # does not govern a later unrelated "I'll".
    assert not _ack("I'll bring bread tomorrow.")
    assert not _ack("All tests passed. I'll write up the summary of the day.".replace("summary", "notes"))
    # Inflections of a real action word still count.
    assert _ack("I'll be reviewing the diff and running the suite.")


def test_waiting_on_user_helpers():
    assert reply_waits_on_user("Does that work?")
    assert reply_waits_on_user("tell me the time and i'll book it")
    assert reply_waits_on_user("let me know how it goes")
    assert reply_waits_on_user("i'll start once you say go")
    assert not reply_waits_on_user("i'll check the logs now.")
    assert not reply_waits_on_user("see https://example.com/page?id=3 for details")
    assert reply_waits_on_async_work("i'll report back when it finishes")
    assert not reply_waits_on_async_work("i'll check the logs now.")


# ── stall guard ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("reply", [
    "Done. Next, I will wait for your decision.",
    "Both options are written up above. Next, I'll wait for you to pick one.",
    "Findings are above. I'll now stand by for your call.",
    "Everything checked out. Now I'll report back once the queued job completes.",
    "Which option do you prefer? Next, I will apply it.",
])
def test_stall_guard_ignores_waiting_replies(reply):
    assert not trailing_continue_intent(reply)


@pytest.mark.parametrize("reply", [
    "Config updated. Let me now run the test suite.",
    "Found the bug in the parser. Now I will apply the fix.",
])
def test_stall_guard_still_catches_real_stalls(reply):
    assert trailing_continue_intent(reply)


# ── pending delegated / background work ─────────────────────────────────────

def test_pending_background_process_is_detected():
    registry = MagicMock()
    registry.running_owned_by.return_value = [object()]
    with patch("terminal_backends.process_registry.process_registry", registry), \
         patch("agent.completion_notices.awaiting.awaits_notification", return_value=False):
        assert has_pending_async_work(SimpleNamespace(), "task-1")


def test_pending_delegation_is_detected_for_the_agents_session():
    agent = SimpleNamespace(_gateway_session_key="gw:key", session_id="sess-1")
    with patch("agent.subagents.background.has_live_for_session", return_value=True) as live:
        assert has_pending_async_work(agent, None)
    live.assert_called_once_with(session_key="gw:key", parent_session_id="sess-1")


def test_nothing_pending_and_lookup_errors_read_as_not_pending():
    agent = SimpleNamespace(_gateway_session_key="", session_id="")
    assert not has_pending_async_work(agent, None)
    with patch("agent.subagents.background.has_live_for_session", side_effect=RuntimeError("boom")):
        assert not has_pending_async_work(SimpleNamespace(session_id="s"), None)


# ── nudge wording ───────────────────────────────────────────────────────────

def test_continuation_nudge_says_it_is_not_approval():
    from agent.conversation_loop import _CODEX_ACK_CONTINUATION_NUDGE as nudge
    assert "NOT a message from the user" in nudge and "NOT approval" in nudge
    assert "send it again unchanged" in nudge


def test_legacy_nudge_rows_are_still_recognised_as_scaffolding():
    from session_rules.turns import (
        _CODEX_ACK_CONTINUATION_NUDGE,
        _LEGACY_CODEX_ACK_CONTINUATION_NUDGE,
        _is_synthetic_compression_user_turn,
    )
    for text in (_CODEX_ACK_CONTINUATION_NUDGE, _LEGACY_CODEX_ACK_CONTINUATION_NUDGE):
        assert _is_synthetic_compression_user_turn({"role": "user", "content": text})


# ── through the real loop ───────────────────────────────────────────────────

@pytest.fixture()
def loop_agent():
    from run_agent import AIAgent
    with (
        patch("tools.schemas.get_tool_definitions", return_value=[]),
        patch("tools.schemas.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
    ):
        agent = AIAgent(
            api_key="test-key-1234567890", base_url="https://openrouter.ai/api/v1",
            quiet_mode=True, skip_context_files=True, skip_memory=True,
        )
        agent.client = MagicMock()
        agent._cached_system_prompt = "You are helpful."
        agent._use_prompt_caching = False
        agent.tool_delay = 0
        agent.compression_enabled = False
        agent.save_trajectories = False
        agent._intent_ack_continuation = True
        agent.valid_tool_names = {"web_search"}
        agent._emit_interim_assistant_message = MagicMock()
        return agent


def _run(agent, replies, task="please help"):
    from tests.agent.test_run_agent import _mock_response
    agent.client.chat.completions.create.side_effect = [
        _mock_response(content=r, finish_reason="stop") for r in replies
    ]
    with (
        patch.object(agent, "_persist_session"),
        patch.object(agent, "_save_trajectory"),
        patch.object(agent, "_cleanup_task_resources"),
        patch("agent.fork_intent_ack.has_pending_async_work", return_value=False),
    ):
        return agent.run_conversation(task)


def test_loop_waiting_on_user_reply_ends_the_turn_untouched(loop_agent):
    reply = "Logged lunch as roughly 650 calories. Tell me what you had for dinner and I'll add it up."
    result = _run(loop_agent, [reply])
    assert loop_agent.client.chat.completions.create.call_count == 1
    assert result["final_response"] == reply
    assert not any(m.get("role") == "user" and "Automatic continuation" in str(m.get("content"))
                   for m in result["messages"])
    loop_agent._emit_interim_assistant_message.assert_not_called()


def test_loop_genuine_ack_is_nudged_without_a_duplicate_interim_message(loop_agent):
    result = _run(loop_agent, ["I'll check the logs now.", "Logs are clean: no errors in the last hour."])
    assert loop_agent.client.chat.completions.create.call_count == 2
    assert result["final_response"] == "Logs are clean: no errors in the last hour."
    # First text stays in the transcript, but is not also delivered to the user as an interim message.
    assert any(m.get("content") == "I'll check the logs now." for m in result["messages"])
    loop_agent._emit_interim_assistant_message.assert_not_called()
    from agent.conversation_loop import _CODEX_ACK_CONTINUATION_NUDGE
    sent = loop_agent.client.chat.completions.create.call_args_list[1].kwargs["messages"]
    assert sent[-1]["content"] == _CODEX_ACK_CONTINUATION_NUDGE


def test_loop_pending_async_work_suppresses_ack_and_stall_nudges(loop_agent):
    from tests.agent.test_run_agent import _mock_response
    for reply in ("I'll check the logs now.", "Config updated. Let me now run the test suite."):
        loop_agent.client.chat.completions.create.reset_mock()
        loop_agent.client.chat.completions.create.side_effect = [_mock_response(content=reply, finish_reason="stop")]
        with (
            patch.object(loop_agent, "_persist_session"),
            patch.object(loop_agent, "_save_trajectory"),
            patch.object(loop_agent, "_cleanup_task_resources"),
            patch("agent.fork_intent_ack.has_pending_async_work", return_value=True),
        ):
            result = loop_agent.run_conversation("please help")
        assert loop_agent.client.chat.completions.create.call_count == 1
        assert result["final_response"] == reply
