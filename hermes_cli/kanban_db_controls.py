"""Operator guards for the native Kanban transitions."""
from __future__ import annotations

import sqlite3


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
