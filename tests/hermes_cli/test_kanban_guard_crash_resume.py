"""A crashed worker whose own PR is open is not stranded by the ``active_pr`` guard.

Event sequence from a real incident: a worker opens a PR and is interrupted by a
gateway restart (``crashed`` with ``owner_interrupted``); the PR stays open, so
every dispatcher tick logged ``respawn_guarded: active_pr`` and nothing woke the
card, and a plain ``kanban_unblock`` was refused because the card was ``ready``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd

PR_COMMENT = "Opened https://github.com/example/repo/pull/364, CI running."


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    import hermes_cli.config as cfgmod
    import hermes_cli.profiles as profmod

    monkeypatch.setattr(profmod, "profile_exists", lambda name: True)
    monkeypatch.setattr(cfgmod, "load_config", lambda *a, **k: {})
    monkeypatch.setattr("hermes_cli.kanban_db_pr_state.all_closed", lambda urls: False)  # PR stays open
    kb.init_db()
    return home


def _spawned():
    calls: list[str] = []

    def spawn(task, workspace, board=None):
        calls.append(task.id)

    return calls, spawn


def _crash(conn, tid, run_id, **payload):
    with kb.write_txn(conn):
        conn.execute("UPDATE task_runs SET outcome='crashed', status='failed', ended_at=? WHERE id=?",
                     (kb.get_task(conn, tid).created_at, run_id))
        kb._append_event(conn, tid, "crashed", payload or None)
        conn.execute("UPDATE tasks SET status='ready', current_run_id=NULL, claim_lock=NULL, "
                     "claim_expires=NULL, worker_pid=NULL WHERE id=?", (tid,))


def _card_with_open_pr(conn):
    tid = kb.create_task(conn, title="sync", assignee="dev")
    run_id = kb.claim_task(conn, tid).current_run_id
    kb.add_comment(conn, tid, author="dev", body=PR_COMMENT)
    return tid, run_id


def test_owner_interrupted_crash_with_open_pr_resumes_once(kanban_home):
    calls, spawn = _spawned()
    with kbc.connect() as conn:
        tid, run_id = _card_with_open_pr(conn)
        _crash(conn, tid, run_id, owner_interrupted=True, pid=1)
        assert kbd.check_respawn_guard(conn, tid) is None
        kbd.dispatch_once(conn, spawn_fn=spawn)
        assert calls == [tid]

        # The resume spent it: a later ordinary crash with the PR still open is guarded.
        _crash(conn, tid, kb.get_task(conn, tid).current_run_id or _latest_run(conn, tid), pid=2)
        assert kbd.check_respawn_guard(conn, tid) == "active_pr"
        kbd.dispatch_once(conn, spawn_fn=spawn)
        assert calls == [tid]


def _latest_run(conn, tid):
    return conn.execute("SELECT id FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 1", (tid,)).fetchone()[0]


def test_ordinary_crash_with_open_pr_stays_guarded(kanban_home):
    with kbc.connect() as conn:
        tid, run_id = _card_with_open_pr(conn)
        _crash(conn, tid, run_id, pid=1)
        assert kbd.check_respawn_guard(conn, tid) == "active_pr"


def test_unblock_on_guarded_ready_card_lifts_one_run(kanban_home):
    calls, spawn = _spawned()
    with kbc.connect() as conn:
        tid, run_id = _card_with_open_pr(conn)
        _crash(conn, tid, run_id, pid=1)
        assert kbd.check_respawn_guard(conn, tid) == "active_pr"

        assert kb.unblock_task(conn, tid) is True
        assert kb.get_task(conn, tid).status == "ready"
        kbd.dispatch_once(conn, spawn_fn=spawn)
        assert calls == [tid]

        _crash(conn, tid, _latest_run(conn, tid), pid=2)  # spent: guarded again
        assert kbd.check_respawn_guard(conn, tid) == "active_pr"


def test_unblock_never_asks_github_inside_the_board_write(kanban_home, monkeypatch):
    """GitHub can take seconds per request; the unblock holds the board's write lock, so it must not wait on it."""
    from hermes_cli import kanban_db_pr_state as prs

    asked = []
    with kbc.connect() as conn:
        tid, run_id = _card_with_open_pr(conn)
        _crash(conn, tid, run_id, pid=1)

        def ask(*_a, **_k):
            asked.append(conn.in_transaction)
            return False

        monkeypatch.setattr(prs, "all_closed", ask)
        monkeypatch.setattr(prs, "ci_finished_since", ask)
        assert kb.unblock_task(conn, tid) is True
        assert asked == []
        # The dispatcher still asks, outside any write, once a run has spent the unblock.
        kb.claim_task(conn, tid)
        _crash(conn, tid, _latest_run(conn, tid), pid=2)
        assert kbd.check_respawn_guard(conn, tid) == "active_pr"
        assert asked and not any(asked)


def test_unblock_on_unguarded_ready_card_is_still_refused(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="plain", assignee="dev")
        assert kb.get_task(conn, tid).status == "ready"
        assert kb.unblock_task(conn, tid) is False
