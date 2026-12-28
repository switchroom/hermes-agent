"""When the ``active_pr`` respawn guard lets a card with an open PR run once more.

The native guard holds a ``ready`` card for 24 hours after a comment links a PR. That is right
for a crashed worker and wrong for a run somebody asked for, so this module releases ONE run
after an unblock, a reviewer's hand-back, the card's own dependency wait ending, or a gateway
restart cutting the run short. It reads only the card's own events and never asks GitHub. It
also writes the ``respawn_guarded`` event once per change of reason, not once per tick.

Invariant: never two workers on one PR. The next ``claimed`` event spends every release.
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


def release_unspent(conn: sqlite3.Connection, task_id: str) -> bool:
    """Whether the card is owed one run that no claim has spent yet. Event ids order it, not
    timestamps: a PR link commented in the same second as the unblock or the reviewer's
    ``changes_requested`` must not re-arm the guard."""
    latest = conn.execute(
        "SELECT id, kind, run_id FROM task_events WHERE task_id = ? "
        "AND kind IN ('unblocked', 'changes_requested', 'claimed') "
        "ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
    if latest is None:
        return False
    return (latest["kind"] != "claimed" or _dependency_wake_unspent(conn, task_id, latest)
            or _interrupt_unspent(conn, task_id, latest))


def _interrupt_unspent(conn: sqlite3.Connection, task_id: str, claimed: sqlite3.Row) -> bool:
    """The newest run (``claimed``) was cut short by its owner (``owner_interrupted``: a gateway
    stop or restart, a user's Stop) and nothing has claimed the card since. The guard stops a
    SECOND worker duplicating a PR; the run that opened it resuming is not that, so one
    respawn is allowed. The next claim spends it, so a crash after that is guarded again."""
    rows = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'crashed' AND id > ? "
        "AND payload LIKE '%owner_interrupted%'", (task_id, claimed["id"])).fetchall()
    from hermes_cli import kanban_db as kb
    return any(kb._json_dict(r[0]).get("owner_interrupted") is True for r in rows)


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
