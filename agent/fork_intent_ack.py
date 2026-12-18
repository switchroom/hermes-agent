"""Switchroom fork: intent-ack / stall nudges must not fire on replies that wait on the user or on queued work.

Fork-only logic behind thin calls in ``agent_runtime_helpers.py`` and ``turn_final_response.py``
(upstream #101868, #128987, #149942, #124885; PRs #101924, #128989). Retire when upstream covers it.
"""

from __future__ import annotations

import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

# Whole-word (inflection-tolerant) form of the markers above. A bare substring match fired on "bread"
# (read), "already" (read), "contest" (test), "prefix" (fix) and so on (#101868).
_ACK_ACTION_RE = re.compile(
    r"\b(?:look(?:ing)?\s+(?:into|at)|inspect\w*|scan\w*|check\w*|analy[sz]\w*|review\w*|explor\w*"
    r"|read(?:ing)?|open(?:ing|ed)?|run(?:ning)?|test(?:ing|s)?|fix(?:ing|es)?|debug\w*|search\w*"
    r"|find(?:ing)?|walk[- ]?through|report(?:ing)?\s+back|summari[sz]\w*)\b"
)
# The future lead must GOVERN the action: same clause, close by ("I'll check the log", not a closing
# "I'll send the results when it ends" on an answer that merely mentions "tests passed").
_ACK_LEAD_ACTION_RE = re.compile(
    r"\b(?:i['\u2019]ll|i will|let me|i can do that|i can help with that)\b[^.!?\n]{0,80}?"
    + _ACK_ACTION_RE.pattern
)
# Deferred or conditional follow-up ("I'll check the logs after the restart", "If it fails I'll look at it",
# "I'll re-run it next week") is a promise about later, not an action the model skipped this turn.
_ACK_DEFERRAL_RE = re.compile(
    r"\b(?:if|when|whenever|once|after|afterwards|before|until|unless|later|tomorrow|tonight|eventually"
    r"|next (?:week|month|time|session|round|run|roll|release|deploy\w*)|in (?:a|an|\d+|few|couple of)\b[^.!?\n]{0,20}"
    r"(?:minutes?|hours?|days?|weeks?)|a (?:week|day|while|month)\b|(?:this|tomorrow) (?:afternoon|evening|morning)"
    r"|the next\b|from now|once more)\b"
)
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?\n])\s+|\n+")


def _has_immediate_lead_action(text: str) -> bool:
    """A future lead governing an action word, in a sentence that is not deferred or conditional."""
    for sentence in _SENTENCE_SPLIT_RE.split(text):
        if _ACK_LEAD_ACTION_RE.search(sentence) and not _ACK_DEFERRAL_RE.search(sentence):
            return True
    return False


# A reply that hands the turn back to the user is a finished turn, not an acknowledgment: it asks
# something, or says what the user must say/send first ("tell me X and I'll do Y", "say go",
# "let me know", "if you want"). Injecting "Continue now" after it can read as the missing approval
# (#128987). Matched on lower-cased text.
_WAITING_ON_USER_RE = re.compile(
    r"\b(?:tell|send|show|give|share|forward|paste|upload|provide|ping|message|text|dm|email)\s+me\b"
    r"|\blet me know\b"
    r"|\b(?:say|reply|respond|answer|type)\s+(?:with\s+)?[\"'\u201c]?(?:yes|go|ok(?:ay)?|approved?|the word|go ahead)\b"
    r"|\b(?:once|when|after|as soon as|if|until|unless)\s+you(?:['\u2019](?:re|ve|d|ll))?\b"
    r"|\byou(?:['\u2019]d| would)? (?:say|tell|give|confirm|approve|send|want|like|prefer|wish)\b"
    r"|\bif (?:useful|helpful|needed|wanted|desired|relevant|that helps)\b"
    r"|\b(?:want|like) me to\b|\b(?:shall|should|may|can) i\b|\bwould you\b|\bdo you\b"
    r"|\bgo[- ]ahead\b|\bsign[- ]off\b"
    r"|\byour (?:go|approval|permission|decision|call|confirmation|ok|okay|answer|reply|input|choice|pick|say)\b"
    r"|\b(?:wait(?:ing)?|hold(?:ing)?|stand(?:ing)? by|pause|paus(?:ing)?)\s+(?:for|until|on)\s+(?:you|your)\b"
    r"|\bup to you\b"
)
# Already-queued asynchronous work: nothing to do until a notification arrives, so "I'll report back
# when it completes" is a correct end of turn (#149942), not a stall.
_ASYNC_HANDOFF_RE = re.compile(
    r"\b(?:when|once|as soon as|after|while)\b[^.!?\n]{0,60}?\b"
    r"(?:finish(?:es|ed)?|complet(?:e|es|ed)|ends?|done|ready|returns?|lands?|arrives?|comes? (?:back|in)"
    r"|reports? back|is in|are in|is back|are back|comes? through)\b"
    r"|\b(?:in the background|in the meantime|notification arrives|notify me|notifies me)\b"
)


def reply_waits_on_user(text: str) -> bool:
    """Whether a reply hands the turn back to the user (question, or "tell me / say go / if you want")."""
    t = (text or "").lower()
    if re.search(r"\?(?=\s|$|[\"'\u2019\u201d)\\])", t):
        return True
    return bool(_WAITING_ON_USER_RE.search(t))


def reply_waits_on_async_work(text: str) -> bool:
    """Whether a reply says it is waiting on already-queued work ("I'll report back when it finishes")."""
    return bool(_ASYNC_HANDOFF_RE.search((text or "").lower()))


def has_pending_async_work(agent, task_id: Any = None) -> bool:
    """Whether this agent still has delegated or background work that will report back on its own:
    a notifying background process, a queued/in-flight completion, or a live async delegation owned by
    this session. While true, an end-of-turn "I'll report back" is correct and must not be nudged
    (#149942). Any lookup failure reads as "nothing pending" (the nudge's pre-existing behaviour)."""
    try:
        if task_id:
            from agent.completion_notices.awaiting import awaits_notification
            from terminal_backends.process_registry import process_registry
            if awaits_notification(process_registry, [str(task_id)]) or process_registry.running_owned_by(str(task_id)):
                return True
    except Exception:
        logger.debug("pending background-process check failed", exc_info=True)
    try:
        from agent.subagents.background import has_live_for_session
        key = str(getattr(agent, "_gateway_session_key", "") or "")
        sid = str(getattr(agent, "session_id", "") or "")
        if (key or sid) and has_live_for_session(session_key=key, parent_session_id=sid):
            return True
    except Exception:
        logger.debug("pending delegation check failed", exc_info=True)
    return False


# The announced "next action" is itself waiting/stopping, not work.
_TRAILING_WAIT_RE = re.compile(
    r"\b(?:wait(?:ing)?|hold(?:ing)?|stand(?:ing)? by|pause|paus(?:ing)?|stop(?:ping)?|sit(?:ting)? tight)\b"
)


def ack_reply_not_actionable(text: str, *, has_pronounless_action: bool) -> bool:
    """True when the ack detector must stay quiet: no governed action, or the reply waits on someone."""
    if not has_pronounless_action and not _has_immediate_lead_action(text):
        return True
    return reply_waits_on_user(text) or reply_waits_on_async_work(text)


def trailing_intent_is_waiting(text: str) -> bool:
    """\"Next, I will wait for your decision.\" announces waiting, not work (#124885)."""
    t = text.strip()
    return reply_waits_on_user(t) or reply_waits_on_async_work(t) or bool(_TRAILING_WAIT_RE.search(t[-160:].lower()))


def emit_interim_unless_ack(agent, interim_msg: dict, continuation_kind: str) -> None:
    """An ack/stall text is a reply the model is about to redo; delivering it shows the user the same
    answer twice on a false positive. Only the degenerate-fragment path keeps its interim delivery."""
    if continuation_kind == "degenerate":
        agent._emit_interim_assistant_message(interim_msg)
