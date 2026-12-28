"""A coordinator that parked itself on a dependency wakes when its parent finishes.

The ``active_pr`` respawn guard holds a ready card whose comments link a PR. A
worker that blocks with ``kind="dependency"`` asked to be resumed when its new
parent is done; the ``promoted`` event that answers it lets ONE run through.
Every other way back to ``ready`` (crash recovery, breaker auto-unblock, loop
breaker) keeps the duplicate-PR guard.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd

PR_COMMENT = "Checkpoint: opened https://github.com/example/repo/pull/44, waiting on the child."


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
    kb.init_db()
    return home


def _spawned():
    calls: list[str] = []

    def spawn(task, workspace, board=None):
        calls.append(task.id)

    return calls, spawn


def _crash_back_to_ready(conn, tid, run_id):
    with kb.write_txn(conn):
        conn.execute(
            "UPDATE task_runs SET outcome='crashed', status='failed', ended_at=? WHERE id=?",
            (kb.get_task(conn, tid).created_at, run_id))
        conn.execute(
            "UPDATE tasks SET status='ready', current_run_id=NULL, claim_lock=NULL, "
            "claim_expires=NULL, worker_pid=NULL WHERE id=?", (tid,))


def _park_on_child(conn, coord):
    """The coordinator's run opens a PR, fans out a child and waits on it."""
    run_id = kb.claim_task(conn, coord).current_run_id
    kb.add_comment(conn, coord, author="dev", body=PR_COMMENT)
    child = kb.create_task(conn, title="child work", assignee="worker")
    kb.link_tasks(conn, child, coord, expected_child_run_id=run_id)
    assert kb.block_task(conn, coord, reason="waiting on the child", kind="dependency",
                         expected_run_id=run_id)
    assert kb.get_task(conn, coord).status == "todo"
    return child


def test_dependency_parked_coordinator_spawns_when_its_parent_completes(kanban_home):
    calls, spawn = _spawned()
    with kbc.connect() as conn:
        coord = kb.create_task(conn, title="coordinator", assignee="dev")
        child = _park_on_child(conn, coord)
        kbd.dispatch_once(conn, spawn_fn=spawn)
        assert coord not in calls

        assert kb.complete_task(conn, child, result="done", force=True)
        kbd.dispatch_once(conn, spawn_fn=spawn)  # one tick after the parent finishes
        assert calls.count(coord) == 1

        # The wake was spent by that run: a crash back to ready is guarded again.
        _crash_back_to_ready(conn, coord, kb.get_task(conn, coord).current_run_id)
        assert kbd.check_respawn_guard(conn, coord) == "active_pr"
        kbd.dispatch_once(conn, spawn_fn=spawn)
        assert calls.count(coord) == 1


def test_crash_recovered_promotion_with_an_open_pr_stays_guarded(kanban_home):
    """An earlier dependency wake was spent; a later run fails, the breaker
    auto-blocks it, and a raised ``failure_limit`` promotes it back. That
    promotion is crash recovery, not a wake."""
    calls, spawn = _spawned()
    with kbc.connect() as conn:
        coord = kb.create_task(conn, title="coordinator", assignee="dev")
        child = _park_on_child(conn, coord)
        kb.complete_task(conn, child, result="done", force=True)
        run_id = kb.claim_task(conn, coord).current_run_id  # spends the wake

        assert kbd._record_task_failure(conn, coord, "worker exited", outcome="spawn_failed",
                                        failure_limit=1, release_claim=True, end_run=True)
        assert kb.get_task(conn, coord).status == "blocked"
        assert run_id is not None

        kbd.dispatch_once(conn, spawn_fn=spawn, failure_limit=5)
        assert kb.get_task(conn, coord).status == "ready"  # promoted by recompute_ready
        assert kbd.check_respawn_guard(conn, coord) == "active_pr"
        assert calls == []


def test_block_loop_promoted_card_stays_guarded(kanban_home):
    """The loop breaker sends the card to triage; specifying it re-queues it
    behind an open parent and the parent's completion promotes it. A loop is
    not a wake, even though a dependency wait came first."""
    from hermes_cli.kanban_triage.promote import specify_triage_task

    calls, spawn = _spawned()
    with kbc.connect() as conn:
        coord = kb.create_task(conn, title="coordinator", assignee="dev")
        child = _park_on_child(conn, coord)
        kb.complete_task(conn, child, result="done", force=True)

        for _ in range(kb.BLOCK_RECURRENCE_LIMIT):
            if kb.get_task(conn, coord).status == "blocked":
                assert kb.unblock_task(conn, coord)
            run_id = kb.claim_task(conn, coord).current_run_id
            assert kb.block_task(conn, coord, reason="same question", kind="needs_input",
                                 expected_run_id=run_id)
        assert kb.get_task(conn, coord).status == "triage"

        gate = kb.create_task(conn, title="gate", assignee="worker")
        kb.link_tasks(conn, gate, coord)
        assert specify_triage_task(conn, coord, allow_loop_parked=True)  # a person releases it
        assert kb.get_task(conn, coord).status == "todo"
        kb.complete_task(conn, gate, result="done", force=True)
        assert kb.get_task(conn, coord).status == "ready"

        assert kbd.check_respawn_guard(conn, coord) == "active_pr"
        kbd.dispatch_once(conn, spawn_fn=spawn)
        assert coord not in calls


def test_never_run_child_promoted_from_creation_wait_is_not_a_wake(kanban_home):
    """A creation-time ``dependency_wait`` carries no run: it never lifts the guard."""
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="parent", assignee="worker")
        card = kb.create_task(conn, title="child", assignee="dev", parents=(parent,))
        kb.add_comment(conn, card, author="ken", body=PR_COMMENT)
        kb.complete_task(conn, parent, result="done", force=True)
        assert kb.get_task(conn, card).status == "ready"
        assert kbd.check_respawn_guard(conn, card) == "active_pr"
