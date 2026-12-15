"""Store an explicit human checkpoint once per request and task."""
from __future__ import annotations

import json
import sqlite3


def add_checkpoint(conn: sqlite3.Connection, task_id: str, author: str, body: str,
                   request_id: str | None) -> int:
    from hermes_cli import kanban_db as kb

    if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 200:
        raise ValueError("human checkpoint requires a nonempty request_id of at most 200 characters")
    now = int(kb.time.time())
    with kb.write_txn(conn, allow_nested=True):
        kb._require_task(conn, task_id)
        for row in conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'checkpoint' ORDER BY id",
            (task_id,),
        ):
            prior = json.loads(row["payload"] or "{}")
            if prior.get("request_id") != request_id:
                continue
            if prior.get("author") != author.strip() or prior.get("body") != body:
                raise ValueError("checkpoint request_id was already used for different content")
            return int(prior["comment_id"])
        cur = conn.execute(
            "INSERT INTO task_comments (task_id, author, body, created_at) "
            "VALUES (?, ?, ?, ?)", (task_id, author.strip(), body, now),
        )
        comment_id = int(cur.lastrowid)
        kb._append_event(conn, task_id, "checkpoint", {
            "author": author.strip(), "body": body, "comment_id": comment_id, "request_id": request_id,
        })
        return comment_id
