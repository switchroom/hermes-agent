"""House: the notifier's delivery of human checkpoints, at least once and a bounded number of times.

A checkpoint send that was begun and never settled (the transport raised, the settle could not be
written, or the gateway stopped mid-send) used to be skipped for good with nothing saying so. Now
it is sent again on the next notifier pass, a possible duplicate being better than a silent drop,
up to ``MAX_SEND_ATTEMPTS`` attempts and only while the checkpoint is younger than
``RESEND_WINDOW_SECONDS``; anything past either bound is abandoned and logged at WARNING. The
state and the bounds live in ``hermes_cli/kanban_db_checkpoint_sends.py``.

``gateway/kanban_watchers_notifier.py`` calls in at three points: once per board before it claims
(:func:`abandon_stale_checkpoints`), once per claim (:func:`uncertain_checkpoint_events`) and once
per checkpoint ping (:func:`send_checkpoint`).
"""

from __future__ import annotations

from functools import partial
from typing import Any, Callable

from gateway.kanban_watchers_common import _to_thread_process_service, logger


def _sends():
    # Late, like the notifier's own kanban imports: the gateway starts without the kanban store.
    from hermes_cli import kanban_db_checkpoint_sends
    return kanban_db_checkpoint_sends


def _age(seconds: int) -> str:
    return f"{seconds / 3600:.1f}h" if seconds < 48 * 3600 else f"{seconds // 86400}d"


def abandon_stale_checkpoints(conn: Any, slug: str, subs: list[dict]) -> None:
    """Give up, without sending, on uncertain checkpoint sends too old to be worth a late duplicate."""
    try:
        abandoned = _sends().abandon_stale_sends(conn, subs)
    except Exception as exc:  # health: allow BLE001 -- a failed sweep never blocks the board's deliveries; the next pass retries
        logger.debug("kanban notifier: stale checkpoint sweep failed for board %s: %s", slug, exc)
        return
    if not abandoned:
        return
    ages = [item.age_seconds for item in abandoned]
    logger.warning(
        "kanban notifier: abandoned %d uncertain checkpoint send(s) on board %s without resending: "
        "older than the %dh resend window (%d task(s), newest %s old, oldest %s old)",
        len(abandoned), slug, _sends().RESEND_WINDOW_SECONDS // 3600,
        len({item.task_id for item in abandoned}), _age(min(ages)), _age(max(ages)))


def uncertain_checkpoint_events(conn: Any, sub: dict, claimed: list) -> list:
    """Checkpoint events of *sub* to send again that the claim itself did not return."""
    if not sub.get("checkpoint_pending_event_ids"):
        return []
    try:
        return _sends().uncertain_send_events(
            conn, task_id=sub["task_id"], platform=sub["platform"], chat_id=sub["chat_id"],
            thread_id=sub.get("thread_id") or "", exclude=[ev.id for ev in claimed])
    except Exception as exc:  # health: allow BLE001 -- runs after the claim moved the cursor: raising would drop *claimed*
        logger.debug("kanban notifier: uncertain checkpoint lookup failed for %s: %s", sub["task_id"], exc)
        return []


def _sub_op(board: Any, op: Callable[..., Any], sub: dict, **extra: Any) -> Any:
    """Run one delivery-state op for *sub* on its board (blocking; mirrors the runner's cursor ops)."""
    from hermes_cli import kanban_db, kanban_db_connect
    with kanban_db.pin_first_board_resolution():
        conn = kanban_db_connect.connect(board=board)
        try:
            return op(conn, task_id=sub["task_id"], platform=sub["platform"], chat_id=sub["chat_id"],
                      thread_id=sub.get("thread_id") or "", **extra)
        finally:
            conn.close()


async def send_checkpoint(notice: Any, ev: Any, msg: str) -> bool:
    """Send one checkpoint ping of *notice*'s batch.

    False stops the batch: its claim is rewound and the next pass sends this checkpoint again.
    """
    sends = _sends()
    decision = await _to_thread_process_service(partial(
        _sub_op, notice.board_slug, sends.begin_checkpoint_send, notice.sub, event_id=ev.id))
    if decision.abandoned is not None:
        gone = decision.abandoned
        logger.warning(
            "kanban notifier: abandoned an uncertain checkpoint send for %s on %s (event %d, %s old, "
            "%d attempt(s)): %s; it may not have reached the chat",
            notice.task_id, notice.platform_str, ev.id, _age(gone.age_seconds), gone.attempts,
            f"older than the {sends.RESEND_WINDOW_SECONDS // 3600}h resend window" if gone.reason == "stale"
            else "no attempts left")
    if not decision.attempt:
        return True
    step = "the send"
    try:
        sent = await notice._send_event(ev, msg)
        # False: the transport was never invoked (a local session with no attached viewer).
        delivered = sent is not False
        # Settled inside the guard: a write that fails here leaves the witness in place, so the send
        # is uncertain like any other. Raising instead would end the whole notifier pass with every
        # later claim of it still unsent and its cursor already moved.
        step = "recording the send"
        await _to_thread_process_service(partial(
            _sub_op, notice.board_slug, sends.settle_checkpoint_send, notice.sub,
            event_id=ev.id, delivered=delivered))
    except Exception as exc:  # health: allow BLE001 -- a failed transport or a failed settle both leave the send uncertain
        logger.warning(
            "kanban notifier: checkpoint send uncertain for %s on %s (event %d, attempt %d/%d, %s failed); "
            "the next pass sends it again while attempts remain: %s",
            notice.task_id, notice.platform_str, ev.id, decision.attempt, sends.MAX_SEND_ATTEMPTS, step, exc)
        notice.clear_failures()
        await notice.rewind()
        return False
    if not delivered:
        await notice.rewind()
        return False
    if decision.attempt > 1:
        logger.info("kanban notifier: resent checkpoint for %s on %s after an uncertain send (event %d, attempt %d/%d)",
                    notice.task_id, notice.platform_str, ev.id, decision.attempt, sends.MAX_SEND_ATTEMPTS)
    notice.clear_failures()
    return True
