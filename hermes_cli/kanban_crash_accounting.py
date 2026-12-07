"""Crash accounting for the Kanban dispatcher's reclaim sweep: who is charged for a dead worker.

Split out of ``kanban_db_dispatch`` (which keeps ``detect_crashed_workers``). The dispatcher's
helpers are imported inside the function: this module is only reached from the sweep, after
``kanban_db_dispatch`` is fully loaded.
"""
from __future__ import annotations

import sqlite3

from hermes_cli import kanban_db as _kb


# A gateway stop or restart interrupts every running worker; nothing about the
# card failed, so its first few such crashes are free retries. The cap stops a
# card that restarts its own gateway (a rollout card, say) from looping forever:
# past it, each interrupt is charged against ``failure_limit`` like any crash.
OWNER_INTERRUPT_FREE_RETRIES = 6


def owner_interrupt_is_free(conn: sqlite3.Connection, task_id: str) -> bool:
    """True while the task's owner-interrupted crashes, counting the one just
    recorded, are within ``OWNER_INTERRUPT_FREE_RETRIES``."""
    rows = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'crashed' "
        "AND payload LIKE '%owner_interrupted%'", (task_id,),
    ).fetchall()
    seen = sum(1 for r in rows if _kb._json_dict(r[0]).get("owner_interrupted") is True)
    return seen <= OWNER_INTERRUPT_FREE_RETRIES


def account_crashes(
    conn: sqlite3.Connection, crash_details: list, failure_limit: int | None = None,
) -> list[str]:
    """Count each crash against the breaker; returns the task ids it tripped.

    Protocol violations get a BOUNDED violation-only budget independent of
    ``consecutive_failures`` (per-task ``max_retries`` takes precedence);
    systemic same-error crashes (>= 3 identical fingerprints this tick) and
    terminal provider errors (credential revoked, model gone — a retry cannot
    heal them) trip immediately. Any other crash is booked against the
    dispatcher's ``failure_limit`` (``kanban.failure_limit``).

    A crash its owner recorded as an interrupted turn (``owner_interrupted``: a
    gateway stop or restart, or a user's Stop) never counts toward the systemic
    trip: one stop interrupts every running worker with the same error, and
    that says nothing about the host. Nor does it charge ``consecutive_failures``
    for the task's first ``OWNER_INTERRUPT_FREE_RETRIES`` such crashes (see
    :func:`owner_interrupt_is_free`); after that it is charged like any crash.
    """
    from hermes_cli.kanban_db_dispatch import (
        _PROTOCOL_VIOLATION_FAILURE_LIMIT, _error_fingerprint, _protocol_violation_streak, _record_task_failure,
    )

    auto_blocked: list[str] = []
    fp_counts: dict[str, int] = {}
    for _, _, _, dead in crash_details:
        if dead.event_payload.get("owner_interrupted"):
            continue
        fp = _error_fingerprint(dead.error_text)
        fp_counts[fp] = fp_counts.get(fp, 0) + 1
    for tid, pid, claimer, dead in crash_details:
        error_text = dead.error_text
        if dead.protocol_violation:
            streak = _protocol_violation_streak(conn, tid)
            trow = conn.execute("SELECT max_retries FROM tasks WHERE id = ?", (tid,)).fetchone()
            if trow is None:
                continue  # task deleted mid-loop
            task_override = _kb._row_get(trow, "max_retries")
            violation_limit = (
                int(task_override) if task_override is not None else _PROTOCOL_VIOLATION_FAILURE_LIMIT
            )
            if streak < violation_limit:
                # Below budget: already back at ``ready`` with the error stamped.
                # No ``_record_task_failure`` — must not consume the unified budget.
                continue
            # ``force_trip``: the decision (incl. per-task ``max_retries``) was
            # already made against the violation streak above.
            tripped = _record_task_failure(
                conn, tid,
                error=error_text,
                outcome="crashed",
                failure_limit=violation_limit,
                force_trip=True,
                release_claim=False,
                end_run=False,
                event_payload_extra={
                    "pid": pid,
                    "claimer": claimer,
                    "protocol_violations": streak,
                    "protocol_violation_limit": violation_limit,
                },
            )
        elif dead.terminal_provider:
            # A retry cannot heal a revoked credential or a missing model, so
            # the whole ``failure_limit`` budget would be spent on identical
            # failures. ``force_trip`` blocks now, sticky: ``recompute_ready``
            # must not auto-resume it before the operator fixes the provider.
            tripped = _record_task_failure(
                conn, tid,
                error=error_text,
                outcome="crashed",
                force_trip=True,
                release_claim=False,
                end_run=False,
                event_payload_extra={"pid": pid, "claimer": claimer, "terminal_provider": True},
            )
        else:
            is_systemic = (not dead.event_payload.get("owner_interrupted")
                           and fp_counts.get(_error_fingerprint(error_text), 0) >= 3)
            extra = {"pid": pid, "claimer": claimer}
            if is_systemic:
                # Trips at 1, below any ``failure_limit``: hold it for an operator.
                extra["sticky"] = True
            tripped = _record_task_failure(
                conn, tid,
                error=error_text,
                outcome="crashed",
                failure_limit=1 if is_systemic else failure_limit,
                release_claim=False,
                end_run=False,
                event_payload_extra=extra,
                # The no-count path: the crashed event is already written, so
                # nothing is relabelled; only ``last_failure_error`` is stamped.
                infrastructure=(dead.event_payload.get("owner_interrupted") is True
                                and owner_interrupt_is_free(conn, tid)),
            )
        if tripped:
            auto_blocked.append(tid)
    return auto_blocked
