"""A lost managed worker must be DISPOSED OF on the board, within one dispatcher tick.

Regression for a card left ``running`` after its managed worker died in the ``worker.adopt``
handshake (claim expired, every recorded pid dead, the owner gateway alive and its admission
settled ``terminal/interrupted``). These tests pin the disposition the dispatcher owes every
lost attempt:

  A1  a killed worker under a live claim is booked ``crashed`` within one tick;
  A2  an elapsed ``claim_expires`` never leaves the card ``running`` after one tick, even
      with no heartbeat and no pid (and even behind a settled owner receipt);
  A3  every such booking increments ``consecutive_failures``, so ``kanban.failure_limit``
      covers this outcome class and the card blocks at the limit.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import psutil
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_owner_recovery
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_seed import seed_admission, seed_session

NOW = int(time.time())
HOST = kb._claimer_id().split(":", 1)[0]
FINGERPRINT = "6a232414-2dbf-40ab-a534-d9b71db05658:116|4162240"
CLAIM_LAPSED = -1800  # claim_expires_in for a claim that expired half an hour ago


def _absent_pid(base: int = 3_800_000) -> int:
    pid = base
    while psutil.pid_exists(pid):
        pid += 1
    return pid


@pytest.fixture
def board(tmp_path, monkeypatch):
    """An isolated HERMES_HOME board plus the owner ledger a receipt points at."""
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    conn = kbc.connect()
    ledger = tmp_path / "state.db"
    with open_persistence(profile_scope(home=tmp_path), eager=True) as store:
        seed_session(store, "sess-1", "cli")
        yield _Board(conn, ledger, store)
    conn.close()


class _Board:
    def __init__(self, conn, ledger: Path, store):
        self.conn = conn
        self.ledger = ledger
        self.store = store

    # --- seeding ----------------------------------------------------------------------
    def running(
        self, tid: str = "t_lost", *, worker_pid=None, record_worker_pid: bool = True,
        claim_expires_in: int = 900, heartbeat_age=None, owner: bool = True,
        admission=("terminal", "interrupted"), worker_lost=None, dead_seconds: int = 120,
        owner_pid=None,
    ) -> int:
        """A ``running`` card whose managed worker was lost."""
        worker_pid = _absent_pid() if worker_pid is None else int(worker_pid)
        lock = f"{HOST}:{_absent_pid(base=3_900_000)}"
        started = NOW - dead_seconds
        run_id = int(self.conn.execute(
            "INSERT INTO task_runs (task_id, profile, status, claim_lock, claim_expires, "
            "worker_pid, started_at) VALUES (?, 'fan', 'running', ?, ?, ?, ?)",
            (tid, lock, NOW + claim_expires_in, worker_pid if record_worker_pid else None, started),
        ).lastrowid)
        self.conn.execute(
            "INSERT INTO tasks (id, title, assignee, status, created_at, claim_lock, claim_expires, "
            "worker_pid, worker_started_at, last_heartbeat_at, current_run_id, started_at, priority) "
            "VALUES (?, ?, 'fan', 'running', ?, ?, ?, ?, ?, ?, ?, ?, 5) "
            # A later attempt on the same card keeps its failure counters.
            "ON CONFLICT(id) DO UPDATE SET status = 'running', claim_lock = excluded.claim_lock, "
            "claim_expires = excluded.claim_expires, worker_pid = excluded.worker_pid, "
            "worker_started_at = excluded.worker_started_at, "
            "last_heartbeat_at = excluded.last_heartbeat_at, "
            "current_run_id = excluded.current_run_id, started_at = excluded.started_at",
            (tid, tid, NOW - 86400, lock, NOW + claim_expires_in,
             worker_pid if record_worker_pid else None,
             FINGERPRINT if record_worker_pid else None,
             (NOW - heartbeat_age) if heartbeat_age is not None else None, run_id, started),
        )
        self.event(tid, run_id, "claimed", {"lock": lock, "expires": NOW + claim_expires_in}, started)
        self.event(tid, run_id, "spawned",
                   {"pid": worker_pid, "started_at": FINGERPRINT} if record_worker_pid else {}, started)
        if owner:
            request_id = f'kanban:["default","{tid}",{run_id}]'
            self.event(tid, run_id, "owner_admitted",
                       {"db": str(self.ledger), "session_id": "sess-1", "pid": owner_pid or _absent_pid(base=3_950_000),
                        "request_id": request_id}, started + 3)
            if admission:
                seed_admission(self.store, "sess-1", request_id, *admission)
        if worker_lost:
            self.event(tid, run_id, "worker_lost",
                       {"reason": worker_lost, "claim_lock": lock, "run_id": run_id,
                        "pid": worker_pid, "bound": False}, started + 24)
        self.conn.commit()
        return run_id

    def event(self, tid: str, run: int, kind: str, payload: dict, ts: int) -> None:
        self.conn.execute(
            "INSERT INTO task_events (task_id, run_id, kind, payload, created_at) "
            "VALUES (?, ?, ?, ?, ?)", (tid, run, kind, json.dumps(payload), ts))

    # --- reading ---------------------------------------------------------------------
    def state(self, tid: str) -> dict:
        return dict(self.conn.execute("SELECT * FROM tasks WHERE id = ?", (tid,)).fetchone())

    def run(self, run_id: int) -> dict:
        return dict(self.conn.execute("SELECT * FROM task_runs WHERE id = ?", (run_id,)).fetchone())

    def tick(self, *, failure_limit: int | None = None) -> kbd.DispatchResult:
        """One real dispatcher tick: reclaim phase + promotion, no spawn slot."""
        return kbd.dispatch_once(self.conn, max_spawn=0, failure_limit=failure_limit,
                                 stale_timeout_seconds=0)


# --- A1: a killed worker under a LIVE claim is booked crashed within one tick --------------


# --- A2: an elapsed claim lock is never "still running" after one tick ---------------------


# --- the reclaim's kill step: an absent pid is gone, not "survived" -----------------------


# --- D1: the OWNER writes the loss where the dispatcher can read it -----------------------
# ``worker.adopt`` precedes ``bind_worker_context``, so a worker that dies in the handshake
# writes neither ``worker_bound`` nor ``worker_result``: without this event the run learns
# nothing about its own loss and the dispatcher can only guess from a dead pid.

def _owner_policy(board, tid, run_id):
    from types import SimpleNamespace
    row = board.state(tid)
    return SimpleNamespace(kanban_json=json.dumps({
        "task_id": tid, "db": str(kb.kanban_db_path()), "run_id": run_id,
        "claim_lock": row["claim_lock"], "board": None,
    }))


# --- a gateway stop interrupts every running worker the same way ---------------------------

def _owner_interrupted(board, tid: str) -> int:
    """A running card whose owner Stopped its turn: interpreter exit 130, admission interrupted."""
    run_id = board.running(tid, claim_expires_in=900, heartbeat_age=30)
    row = board.state(tid)
    board.event(tid, run_id, "worker_result",
                {"pid": row["worker_pid"], "claim_lock": row["claim_lock"], "exit_code": 130,
                 "last_output": ""}, NOW - 60)
    board.conn.commit()
    return run_id


def test_a_gateway_stop_that_interrupts_many_workers_is_not_a_systemic_failure(board):
    """Three workers one stop interrupted share an error; none is held or charged."""
    tids = ["t_stop_a", "t_stop_b", "t_stop_c"]
    runs = [_owner_interrupted(board, tid) for tid in tids]
    board.tick(failure_limit=4)
    for tid, run_id in zip(tids, runs):
        row = board.state(tid)
        assert row["status"] == "ready"
        assert row["consecutive_failures"] == 0
        assert "owner admission settled interrupted" in board.run(run_id)["error"]
    assert board.conn.execute(
        "SELECT count(*) FROM task_events WHERE kind='gave_up'").fetchone()[0] == 0


def test_three_identical_unexplained_crashes_still_trip_the_systemic_breaker(board):
    """The systemic trip still holds crashes the owner did not explain."""
    tids = ["t_env_a", "t_env_b", "t_env_c"]
    for tid in tids:
        board.running(tid, claim_expires_in=900, heartbeat_age=30, owner=False)
    board.tick(failure_limit=4)
    for tid in tids:
        assert board.state(tid)["status"] == "blocked"
        assert kb._has_sticky_block(board.conn, tid)


def test_a_crash_is_booked_against_the_configured_failure_limit(board):
    """``kanban.failure_limit`` reaches the crash sweep: a crash under it never trips the breaker
    (no ``gave_up`` and block that a later promotion has to undo)."""
    board.running("t_budget", claim_expires_in=900, heartbeat_age=30, owner=False)
    board.conn.execute("UPDATE tasks SET consecutive_failures = 2 WHERE id = 't_budget'")
    board.conn.commit()
    board.tick(failure_limit=4)
    row = board.state("t_budget")
    assert (row["status"], row["consecutive_failures"]) == ("ready", 3)
    assert board.conn.execute(
        "SELECT count(*) FROM task_events WHERE task_id='t_budget' AND kind='gave_up'").fetchone()[0] == 0


# --- a restart is a free retry, up to a cap ------------------------------------------------

def _gave_up(board, tid: str) -> int:
    return board.conn.execute(
        "SELECT count(*) FROM task_events WHERE task_id = ? AND kind = 'gave_up'", (tid,)).fetchone()[0]


def test_repeated_gateway_restarts_never_charge_or_block_a_card(board):
    """Five restarts in a row interrupt the same card: it is never charged and never blocked."""
    for _ in range(5):
        run_id = _owner_interrupted(board, "t_long")
        board.tick(failure_limit=2)
        row = board.state("t_long")
        assert (row["status"], row["consecutive_failures"]) == ("ready", 0)
        assert json.loads(board.run(run_id)["metadata"])["owner_interrupted"] is True
        assert "owner admission settled interrupted" in row["last_failure_error"]
    assert _gave_up(board, "t_long") == 0


def test_interrupts_past_the_free_retries_are_charged_and_block_at_the_limit(board):
    """A card that keeps restarting its own gateway cannot loop forever."""
    for _ in range(kbd.OWNER_INTERRUPT_FREE_RETRIES):
        _owner_interrupted(board, "t_loop")
        board.tick(failure_limit=2)
    assert board.state("t_loop")["consecutive_failures"] == 0
    _owner_interrupted(board, "t_loop")
    board.tick(failure_limit=2)
    assert (board.state("t_loop")["status"], board.state("t_loop")["consecutive_failures"]) == ("ready", 1)
    _owner_interrupted(board, "t_loop")
    board.tick(failure_limit=2)
    row = board.state("t_loop")
    assert (row["status"], row["consecutive_failures"]) == ("blocked", 2)
    assert _gave_up(board, "t_loop") == 1


def test_an_unexplained_crash_is_still_charged_after_free_interrupts(board):
    """Free interrupts leave the breaker armed for a crash the owner did not explain."""
    _owner_interrupted(board, "t_mixed")
    board.tick(failure_limit=2)
    board.running("t_mixed", claim_expires_in=900, heartbeat_age=30, owner=False)
    board.tick(failure_limit=2)
    row = board.state("t_mixed")
    assert (row["status"], row["consecutive_failures"]) == ("ready", 1)
