"""House: delivery state for human checkpoints, at least once and a bounded number of times.

The gateway notifier sends each ``checkpoint`` event (``kanban comment --human-checkpoint``) to
every subscribed chat. ``kanban_notify_subs.checkpoint_pending_event_ids`` is the durable witness
of a send that was begun and not settled: the event id is appended once per begun attempt, so an
id listed twice has been tried twice. A witness that outlives its send (the transport raised, or
the gateway stopped mid-send) marks an UNCERTAIN send: the chat may or may not hold the message.

An uncertain send is made again, preferring a possible duplicate over a silent drop, until
``MAX_SEND_ATTEMPTS`` attempts were begun or the checkpoint is older than
``RESEND_WINDOW_SECONDS``. Past either bound it is abandoned: the witness is cleared, the event is
marked as pinged so it is never sent again, and the caller logs it.
"""
from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from typing import Iterable, Literal, Optional

from hermes_cli import kanban_db as _kb
from hermes_cli.kanban_db_notify import _SUB_KEY_WHERE, _sub_key

MAX_SEND_ATTEMPTS = 3
RESEND_WINDOW_SECONDS = 24 * 3600

_ROW_SQL = "SELECT checkpoint_pending_event_ids, last_ping_event_id FROM kanban_notify_subs " + _SUB_KEY_WHERE


@dataclass(frozen=True)
class Abandoned:
    """One uncertain send that will never be made again."""

    task_id: str
    event_id: int
    attempts: int
    age_seconds: int
    reason: Literal["stale", "attempts"]


@dataclass(frozen=True)
class SendDecision:
    """``attempt`` is the 1-based attempt to make now; 0 means do not send."""

    attempt: int
    abandoned: Optional[Abandoned] = None


def _age_seconds(conn: sqlite3.Connection, event_id: int) -> int:
    """Seconds since the checkpoint was written; a missing event is older than any window."""
    row = conn.execute("SELECT * FROM task_events WHERE id = ? AND kind = 'checkpoint'", (event_id,)).fetchone()
    created_at = _kb.Event.from_row(row).created_at if row is not None else 0
    return int(time.time()) - created_at


def _write_pending(conn: sqlite3.Connection, key: tuple, pending: list[int], pinged: int = 0) -> None:
    conn.execute("UPDATE kanban_notify_subs SET checkpoint_pending_event_ids = ?, "
                 "last_ping_event_id = MAX(last_ping_event_id, ?) " + _SUB_KEY_WHERE,
                 (json.dumps(pending), pinged, *key))


def begin_checkpoint_send(
    conn: sqlite3.Connection, *, task_id: str, platform: str, chat_id: str,
    thread_id: Optional[str] = None, event_id: int,
) -> SendDecision:
    """Record one attempt before the transport is invoked, or say why there is none to make."""
    key = _sub_key(task_id, platform, chat_id, thread_id)
    with _kb.write_txn(conn):
        row = conn.execute(_ROW_SQL, key).fetchone()
        if row is None:
            return SendDecision(0)
        pending = json.loads(row["checkpoint_pending_event_ids"] or "[]")
        attempts = pending.count(event_id)
        if not attempts:
            if int(row["last_ping_event_id"]) >= event_id:
                return SendDecision(0)  # Delivered, or abandoned, on an earlier pass.
        else:
            age = _age_seconds(conn, event_id)
            reason = ("stale" if age > RESEND_WINDOW_SECONDS
                      else "attempts" if attempts >= MAX_SEND_ATTEMPTS else None)
            if reason is not None:
                _write_pending(conn, key, [item for item in pending if item != event_id], event_id)
                return SendDecision(0, Abandoned(task_id, event_id, attempts, age, reason))
        _write_pending(conn, key, [*pending, event_id])
        return SendDecision(attempts + 1)


def settle_checkpoint_send(
    conn: sqlite3.Connection, *, task_id: str, platform: str, chat_id: str,
    thread_id: Optional[str] = None, event_id: int, delivered: bool,
) -> None:
    """Close the attempt just begun: delivered, or proven never to have reached the transport.

    A delivery clears every witness of the event. A send the transport never saw takes back only
    its own attempt, so an earlier uncertain attempt still counts toward the bound.
    """
    key = _sub_key(task_id, platform, chat_id, thread_id)
    with _kb.write_txn(conn):
        row = conn.execute(_ROW_SQL, key).fetchone()
        if row is None:
            return
        pending = json.loads(row["checkpoint_pending_event_ids"] or "[]")
        if delivered:
            _write_pending(conn, key, [item for item in pending if item != event_id], event_id)
        elif event_id in pending:
            pending.remove(event_id)
            _write_pending(conn, key, pending)


def uncertain_send_events(
    conn: sqlite3.Connection, *, task_id: str, platform: str, chat_id: str,
    thread_id: Optional[str] = None, exclude: Iterable[int] = (),
) -> list[_kb.Event]:
    """Checkpoint events of one subscription whose earlier send is uncertain, oldest first.

    The subscription's cursor is already past these events (the gateway stopped between claim and
    settle), so the ordinary claim never returns them again: this is how they are found.
    """
    row = conn.execute(_ROW_SQL, _sub_key(task_id, platform, chat_id, thread_id)).fetchone()
    wanted = sorted(set(json.loads(row["checkpoint_pending_event_ids"] or "[]")) - set(exclude)) if row else []
    if not wanted:
        return []
    rows = conn.execute(
        "SELECT * FROM task_events WHERE task_id = ? AND kind = 'checkpoint' AND id IN ("
        + ",".join("?" for _ in wanted) + ") ORDER BY id", (task_id, *wanted)).fetchall()
    return [_kb.Event.from_row(item) for item in rows]


def abandon_stale_sends(conn: sqlite3.Connection, subs: Iterable[dict]) -> list[Abandoned]:
    """Abandon every uncertain send of *subs* that is older than the resend window.

    *subs* are ``list_notify_subs`` rows. Their witness lists gate the work (no witness, no
    statement); each row is read again inside the write transaction before it is changed.
    """
    waiting = [sub for sub in subs if sub.get("checkpoint_pending_event_ids")]
    stale = {event_id: age for sub in waiting for event_id in set(sub["checkpoint_pending_event_ids"])
             if (age := _age_seconds(conn, event_id)) > RESEND_WINDOW_SECONDS}
    if not stale:
        return []
    abandoned: list[Abandoned] = []
    with _kb.write_txn(conn):
        for sub in waiting:
            key = _sub_key(sub["task_id"], sub["platform"], sub["chat_id"], sub.get("thread_id"))
            row = conn.execute(_ROW_SQL, key).fetchone()
            pending = json.loads(row["checkpoint_pending_event_ids"] or "[]") if row else []
            dropped = sorted({item for item in pending if item in stale})
            if not dropped:
                continue
            _write_pending(conn, key, [item for item in pending if item not in stale], dropped[-1])
            abandoned += [Abandoned(sub["task_id"], item, pending.count(item), stale[item], "stale")
                          for item in dropped]
    return abandoned
