"""What the dispatcher does with a card the ``active_pr`` respawn guard refuses.

The native guard holds the card in ``ready`` while a linked PR is open. This
module only lifts that hold when a respawn cannot duplicate a PR (an unspent
explicit unblock, an unspent wake from the card's own dependency wait, an unspent
owner-side requeue, an unspent CI finish on the linked PR, or GitHub reports every
linked PR closed: ``kanban_db_pr_state``), and writes the card's ``respawn_guarded``
event once per change of reason rather than once per tick.

Invariant: never two workers on one PR, and never strand the PR's owner. Every release
is ONE run, spent by the next ``claimed`` event, so a lifted card cannot fan out.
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
    return (latest["kind"] == "unblocked" or _dependency_wake_unspent(conn, task_id, latest)
            or _interrupt_unspent(conn, task_id, latest) or _unknown_outcome_unspent(conn, task_id, latest))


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


_UNKNOWN_OUTCOME_NOTE = "owner admission settled unknown"


def _unknown_outcome_unspent(conn: sqlite3.Connection, task_id: str, claimed: sqlite3.Row) -> bool:
    """The newest run (``claimed``) ended with the owner unable to say how (admission settled
    ``unknown``) and the card was requeued: a ``crashed`` event whose ``attempt_note`` says so,
    or a ``reclaimed`` one whose run error does. The requeue only happens once nothing can still
    be executing the attempt, so the run that opened the PR resuming is not a second worker. One
    respawn is allowed; the next claim spends it."""
    from hermes_cli.kanban_db_dispatch import WORKER_OUTPUT_SEP

    # Structured fields only: a worker's last output (in the crashed payload and the run
    # error) can quote the note and must not lift the guard.
    rows = conn.execute(
        "SELECT e.kind, json_extract(e.payload, '$.attempt_note'), r.error FROM task_events e "
        "LEFT JOIN task_runs r ON r.id = e.run_id "
        "WHERE e.task_id = ? AND e.id > ? AND e.kind IN ('crashed', 'reclaimed')",
        (task_id, claimed["id"])).fetchall()
    for kind, attempt_note, error in rows:
        if kind == "crashed" and attempt_note == _UNKNOWN_OUTCOME_NOTE:
            return True
        if kind == "reclaimed" and (error or "").split(WORKER_OUTPUT_SEP, 1)[0].rstrip().endswith(
                f"[{_UNKNOWN_OUTCOME_NOTE}]"):
            return True
    return False


def ci_finish_unspent(conn: sqlite3.Connection, task_id: str, pr_urls: list[str]) -> bool:
    """The exact-head CI of a linked PR finished (success or failure) after the card's newest
    claim, so the run that opened the PR has a result to act on and nothing has woken it. The
    claim time spends it: the next claim is newer than the finish, so one CI finish releases one
    run. Needs a claim: a card that never ran does not own the PR."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_pr_state

    claim = conn.execute(
        "SELECT created_at FROM task_events WHERE task_id = ? AND kind = 'claimed' "
        "ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
    claimed_at = kb._to_epoch(claim[0]) if claim is not None else None
    return claimed_at is not None and kanban_db_pr_state.ci_finished_since(pr_urls, claimed_at)


def lift_for_one_run(conn: sqlite3.Connection, task_id: str) -> bool:
    """``kanban_unblock`` on a ``ready`` card the ``active_pr`` guard holds: record the explicit
    unblock so ONE run is let through (:func:`unblock_unspent`), instead of refusing the card
    for not being ``blocked``. False when the card is not ``ready`` or is not held by that guard.
    Runs inside the caller's write transaction, so it never asks GitHub: a slow answer would hold the
    board's write lock. A linked PR counts as open here; if it is closed the card may run anyway."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_respawn_guard import check_respawn_guard

    if kb._task_status(conn, task_id) != "ready" or check_respawn_guard(conn, task_id, ask_github=False) != "active_pr":
        return False
    kb._append_event(conn, task_id, "unblocked", {"status": "ready", "resume_status": "ready", "guard": "active_pr"})
    return True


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


def pr_wait_lifted(conn: sqlite3.Connection, task_id: str, pr_urls: list[str], *, ask_github: bool = True) -> bool:
    """``active_pr`` does not hold: an unspent explicit unblock or dependency
    wake or owner requeue, GitHub reports every PR the recent comments link closed, or a linked
    PR's CI finished since the last claim: a respawn cannot duplicate a PR, and the PR's owner
    is not stranded. ``ask_github=False`` (a caller holding the write lock) decides on the card's
    own events alone."""
    from hermes_cli import kanban_db_pr_state

    return unblock_unspent(conn, task_id) or (ask_github and (
        kanban_db_pr_state.all_closed(pr_urls) or ci_finish_unspent(conn, task_id, pr_urls)))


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
