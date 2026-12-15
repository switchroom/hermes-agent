"""Task-event and operator guards for the native Kanban transitions."""
from __future__ import annotations

import sqlite3
from typing import Optional


def _event_matches(conn: sqlite3.Connection, task_id: str, expected_event_id: Optional[int]) -> bool:
    if expected_event_id is None:
        return True
    if type(expected_event_id) is not int or expected_event_id < 1:
        raise ValueError("expected_event_id must be a positive integer")
    row = conn.execute("SELECT MAX(id) FROM task_events WHERE task_id = ?", (task_id,)).fetchone()
    return row[0] == expected_event_id


def reaffirm_stop(conn, task_id, row, reason, kind, expected_event_id):
    """Invalidate an older resume without touching the parked block or run."""
    from hermes_cli import kanban_db as kb

    if row["current_run_id"] is not None or expected_event_id is None or kind != "needs_input":
        return False
    source_status = kb._resume_status_from_events(conn, task_id)
    kb._append_event(conn, task_id, "blocked", {
        "kind": row["block_kind"], "reason": reason, "reaffirmed": True,
        "source_status": source_status,
    })
    return True


def _triaged_by_block_loop(conn: sqlite3.Connection, task_id: str) -> bool:
    """In ``triage`` because the block-loop breaker routed a worker block there.

    ``unblock`` is the operator's answer to that block, like any other. A card
    filed into triage for specification still goes through ``specify``."""
    row = conn.execute(
        "SELECT t.status, (SELECT e.kind FROM task_events e WHERE e.task_id = t.id AND e.kind IN "
        "('blocked', 'block_loop_detected', 'unblocked', 'promoted', 'specified', 'status') "
        "ORDER BY e.id DESC LIMIT 1) AS last_kind FROM tasks t WHERE t.id = ?", (task_id,),
    ).fetchone()
    return row is not None and row["status"] == "triage" and row["last_kind"] == "block_loop_detected"
