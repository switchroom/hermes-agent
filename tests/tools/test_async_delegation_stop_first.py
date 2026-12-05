"""Stopping an async delegation interrupts the child first; nothing durable gates the signal.

Regression for HF-894: the fork once journalled a stop intent in state.db before
signalling a child and skipped the signal when that write failed, and it rewrote a
child's late success as "interrupted". Stop now matches upstream: interrupt first,
report what the child actually returned, and still open a state.db an older build
created with the retired stop columns.
"""

import sqlite3
import threading
from contextlib import closing

import pytest

from agent.subagents import background as ad
from terminal_backends.process_registry import process_registry
from tests.waiting import wait_until


@pytest.fixture(autouse=True)
def _clean_state(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setattr(ad, "worker_ledger", lambda: None)
    ad._reset_for_tests()
    while not process_registry.completion_queue.empty():
        process_registry.completion_queue.get_nowait()
    yield
    wait_until(lambda: not ad.active_count(), timeout=10, what="delegation workers finished")
    ad._reset_for_tests()
    while not process_registry.completion_queue.empty():
        process_registry.completion_queue.get_nowait()


def _event_for(delegation_id):
    found = {}

    def arrived():
        while not process_registry.completion_queue.empty():
            evt = process_registry.completion_queue.get_nowait()
            if evt.get("delegation_id") == delegation_id:
                found["evt"] = evt
        return "evt" in found

    wait_until(arrived, timeout=10, what=f"completion event for {delegation_id}")
    return found["evt"]


def _dispatch_blocked(result):
    """A running child that returns ``result`` once its interrupt function is called."""
    release, interrupts = threading.Event(), []

    def runner():
        assert release.wait(timeout=30), "child was never interrupted"
        return result

    def interrupt_fn():
        interrupts.append(1)
        release.set()

    handle = ad.dispatch_async_delegation(
        goal="stop me", context=None, toolsets=None, role="leaf", model="m",
        session_key="owner", parent_session_id="parent", runner=runner,
        interrupt_fn=interrupt_fn, max_async_children=1,
    )
    assert handle["status"] == "dispatched"
    return handle["delegation_id"], interrupts


@pytest.mark.parametrize("stop", ["session", "all"])
def test_stop_interrupts_the_child_while_the_store_is_failing(monkeypatch, stop):
    delegation_id, interrupts = _dispatch_blocked(
        {"status": "interrupted", "summary": None, "error": "cancelled"})

    def broken_store():
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(ad, "_ledger", broken_store)
    stopped = (ad.interrupt_for_session(parent_session_id="parent", reason="user_stop") if stop == "session"
               else ad.interrupt_all(reason="shutdown"))

    assert (stopped, len(interrupts)) == (1, 1)
    # The durable completion write fails too; the parent still hears about it in memory.
    assert _event_for(delegation_id)["status"] == "interrupted"


def test_a_late_child_success_after_stop_is_reported_as_returned():
    delegation_id, interrupts = _dispatch_blocked({"status": "completed", "summary": "finished anyway"})

    assert ad.interrupt_for_session(parent_session_id="parent", reason="user_stop") == 1
    evt = _event_for(delegation_id)

    assert interrupts == [1]
    assert (evt["status"], evt["summary"]) == ("completed", "finished anyway")
    durable = ad.get_durable_delegation(delegation_id)
    assert durable is not None and durable["state"] == "completed"


_RETIRED_STOP_COLUMNS = (
    "    stop_state TEXT NOT NULL DEFAULT '',\n"
    "    stop_reason TEXT,\n"
    "    stop_requested_at REAL,\n"
    "    stop_acknowledged_at REAL,\n"
)


def test_a_state_db_with_the_retired_stop_columns_still_runs_delegations(tmp_path):
    from persistence.sqlite._schema_ddl import SCHEMA_SQL

    anchor = "    task_json TEXT,\n"
    start = SCHEMA_SQL.index("CREATE TABLE IF NOT EXISTS async_delegations")
    at = SCHEMA_SQL.index(anchor, start) + len(anchor)
    with closing(sqlite3.connect(tmp_path / "state.db")) as conn, conn:
        conn.executescript(SCHEMA_SQL[:at] + _RETIRED_STOP_COLUMNS + SCHEMA_SQL[at:])
        conn.execute(
            "INSERT INTO async_delegations (delegation_id, origin_session, origin_ui_session_id, state,"
            " dispatched_at, updated_at, stop_state, stop_reason, stop_requested_at)"
            " VALUES ('old-stop', 'owner', '', 'running', 1.0, 1.0, 'cancel_requested', 'shutdown', 1.0)")

    delegation_id, interrupts = _dispatch_blocked({"status": "completed", "summary": "done"})
    assert ad.interrupt_for_session(parent_session_id="parent", reason="user_stop") == 1
    assert interrupts == [1]
    assert _event_for(delegation_id)["status"] == "completed"
    durable = ad.get_durable_delegation(delegation_id)
    assert durable is not None and durable["state"] == "completed"

    with closing(sqlite3.connect(tmp_path / "state.db")) as conn:
        stop_columns = conn.execute(
            "SELECT stop_state, stop_reason FROM async_delegations WHERE delegation_id=?", (delegation_id,)).fetchone()
    assert stop_columns == ("", None)  # retired columns stay in place, unused
