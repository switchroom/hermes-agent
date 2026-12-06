"""What the dispatcher does with a card the ``active_pr`` respawn guard refuses.

The native guard holds the card in ``ready`` while a linked PR is open. This
module only lifts that hold when a respawn cannot duplicate a PR (an unspent
explicit unblock, or GitHub reports every linked PR closed:
``kanban_db_pr_state``), and writes the
card's ``respawn_guarded`` event once per change of reason rather than once per
tick.
"""
from __future__ import annotations

import sqlite3


def unblock_unspent(conn: sqlite3.Connection, task_id: str) -> bool:
    """An explicit unblock (orchestrator-only: CLI / ``kanban_unblock``) that no
    claim has spent yet: a deliberate "run it anyway" for ONE run. Event ids
    order it, not timestamps, so a PR link in the unblock's own same-second
    comment cannot re-arm the guard."""
    latest = conn.execute(
        "SELECT kind FROM task_events WHERE task_id = ? AND kind IN ('unblocked', 'claimed') "
        "ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()
    return latest is not None and latest["kind"] == "unblocked"


def pr_wait_lifted(conn: sqlite3.Connection, task_id: str, pr_urls: list[str]) -> bool:
    """``active_pr`` does not hold: an unspent explicit unblock, or GitHub reports
    every PR the recent comments link closed, so a respawn cannot duplicate one."""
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
