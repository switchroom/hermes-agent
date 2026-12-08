"""What the dispatcher does with a card the ``active_pr`` respawn guard refuses.

The native guard holds the card in ``ready`` while a linked PR is open. This
module only lifts that hold when a respawn cannot duplicate a PR (an unspent
explicit unblock, an unspent wake from the card's own dependency wait, or
GitHub reports every linked PR closed: ``kanban_db_pr_state``), and writes the
card's ``respawn_guarded`` event once per change of reason rather than once per
tick.
"""
from __future__ import annotations

import sqlite3

# Events that end, restart or re-route a card some other way. One of these between
# a run's own ``dependency_wait`` and its ``promoted`` means the card did not come
# back because its parent finished (crash recovery, breaker, loop breaker, operator
# move), so the wake does not count and the guard holds.
_REROUTE_KINDS = (
    "claimed", "blocked", "block_loop_detected", "gave_up", "crashed", "reclaimed",
    "timed_out", "stale", "spawn_failed", "rate_limited", "worker_lost",
    "protocol_violation", "status", "completed", "review_requested",
    "changes_requested", "review_reopened", "scheduled", "unblocked", "archived",
    "promoted_manual", "specified",
)


def unblock_unspent(conn: sqlite3.Connection, task_id: str) -> bool:
    """A deliberate "run it now" for ONE run that no claim has spent yet: an
    explicit unblock (orchestrator-only: CLI / ``kanban_unblock``), or the
    promotion that answers the card's own dependency wait (see
    :func:`_dependency_wake_unspent`). Event ids order it, not timestamps, so a PR
    link in the unblock's own same-second comment cannot re-arm the guard."""
    latest = conn.execute(
        "SELECT id, kind, run_id FROM task_events WHERE task_id = ? AND kind IN ('unblocked', 'claimed') "
        "ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
    if latest is None:
        return False
    return latest["kind"] == "unblocked" or _dependency_wake_unspent(conn, task_id, latest)


def _dependency_wake_unspent(conn: sqlite3.Connection, task_id: str, claimed: sqlite3.Row) -> bool:
    """The newest run (``claimed``) ended in the worker's own ``dependency_wait``
    and the next lifecycle event after it is ``promoted``: its parent finished,
    which is the wake the worker asked for. Only a worker's dependency block
    carries the run id; a creation-time or link-time wait has none, so a card that
    never ran, or was crash-recovered, auto-unblocked or loop-broken, stays guarded."""
    if claimed["run_id"] is None:
        return False
    wait = conn.execute(
        "SELECT id FROM task_events WHERE task_id = ? AND kind = 'dependency_wait' "
        "AND run_id = ? AND id > ? ORDER BY id LIMIT 1",
        (task_id, claimed["run_id"], claimed["id"])).fetchone()
    if wait is None:
        return False
    marks = ", ".join("?" for _ in _REROUTE_KINDS)
    nxt = conn.execute(
        f"SELECT kind FROM task_events WHERE task_id = ? AND id > ? AND kind IN ('promoted', {marks}) "
        "ORDER BY id LIMIT 1", (task_id, wait["id"], *_REROUTE_KINDS)).fetchone()
    return nxt is not None and nxt["kind"] == "promoted"


def pr_wait_lifted(conn: sqlite3.Connection, task_id: str, pr_urls: list[str]) -> bool:
    """``active_pr`` does not hold: an unspent explicit unblock or dependency
    wake, or GitHub reports every PR the recent comments link closed, so a
    respawn cannot duplicate one."""
    from hermes_cli import kanban_db_pr_state

    return unblock_unspent(conn, task_id) or kanban_db_pr_state.all_closed(pr_urls)


def record_respawn_guard(conn: sqlite3.Connection, task_id: str, reason: str) -> None:
    """Make a refused spawn visible without writing a row every tick: the event is
    written only when it differs from the card's latest event, so ``hermes kanban
    tail`` still says why the card waits."""
    from hermes_cli import kanban_db as kb

    payload = {"reason": reason}
    with kb.write_txn(conn):
        last = conn.execute(
            "SELECT kind, payload FROM task_events WHERE task_id = ? "
            "ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
        if last is None or last["kind"] != "respawn_guarded" or last["payload"] != kb._json_or_null(payload):
            kb._append_event(conn, task_id, "respawn_guarded", payload)
