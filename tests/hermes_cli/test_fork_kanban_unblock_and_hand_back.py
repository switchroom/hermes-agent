"""An operator can unblock a card the block-loop breaker sent to ``triage``, and a
reviewer's hand-back runs once even when its PR link lands in the same second.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd

PR_44 = "https://github.com/example/repo/pull/44"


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
    return calls, lambda task, workspace, board=None: calls.append(task.id)


def _status(conn, tid):
    return conn.execute("SELECT status FROM tasks WHERE id = ?", (tid,)).fetchone()["status"]


def test_hf654_human_steps_after_a_merged_pr_never_park_or_triage(kanban_home):
    """Replay of the incident: a worker merges its PR, blocks for a human step,
    blocks again for the next one (the breaker sends it to triage), the
    operator unblocks it from triage, and the guard must not re-block it."""
    calls, spawn = _spawned()
    pr = "https://github.com/example/private-fleet/pull/1101"
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="move gymbro", assignee="dev")
        kb.claim_task(conn, tid)
        assert kb.block_task(conn, tid, reason="approve access", kind="needs_input")
        assert kb.unblock_task(conn, tid)
        kb.claim_task(conn, tid)
        kb.add_comment(conn, tid, author="dev", body=f"The change is merged ({pr}).")
        assert kb.block_task(conn, tid, reason="restart the gateway", kind="needs_input")
        assert _status(conn, tid) == "triage"

        # Supported path back: a person unblocks it (``hermes kanban unblock <id>``).
        assert kb.promote_task(conn, tid, actor="ken")[0] is False
        assert kb.unblock_task(conn, tid, allow_loop_parked=True)
        assert _status(conn, tid) == "ready"
        kbd.dispatch_once(conn, spawn_fn=spawn)
        assert calls == [tid]

        # The next genuine human step is a normal block, not an instant re-triage.
        assert kb.block_task(conn, tid, reason="sign in to Garmin", kind="needs_input")
        assert _status(conn, tid) == "blocked"


def test_unblock_does_not_skip_specification_of_a_filed_triage_card(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="rough idea", assignee="dev", triage=True)
        assert _status(conn, tid) == "triage"
        assert kb.unblock_task(conn, tid, allow_loop_parked=True) is False
        assert _status(conn, tid) == "triage"


def test_unblock_from_block_loop_triage_lands_ready(kanban_home):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="loops", assignee="dev")
        for _ in range(kb.BLOCK_RECURRENCE_LIMIT):
            kb.claim_task(conn, tid)
            kb.block_task(conn, tid, reason="same ask", kind="needs_input")
            if _status(conn, tid) == "blocked":
                assert kb.unblock_task(conn, tid)
        assert _status(conn, tid) == "triage"
        assert kb.unblock_task(conn, tid) is False  # held: only a person releases it
        assert kb.unblock_task(conn, tid, allow_loop_parked=True)
        assert _status(conn, tid) == "ready"


def test_a_worker_block_still_pings(kanban_home):
    from gateway.kanban_watchers_notifier import _KanbanNotification

    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="needs Ken", assignee="dev")
        kb.block_task(conn, tid, reason="approve access", kind="needs_input")
        events = [ev for ev in kb.list_events(conn, tid) if ev.kind == "blocked"]
        task = kb.get_task(conn, tid)
    sub = {"task_id": tid, "platform": "telegram", "chat_id": "ken", "delivery_mode": "notify+wake"}
    notice = _KanbanNotification(SimpleNamespace(), {"sub": sub, "task": task, "events": events},
                                 platform_cls=None, sub_fail_counts={})
    assert notice.format_event(events[0])
    notice.build_wake_text()
    assert notice.wake_kinds == {"blocked"}


def test_a_reviewer_hand_back_in_the_same_second_as_its_pr_link_runs_once(kanban_home, monkeypatch):
    """The reviewer comments the PR link and requests changes within one second, so the
    timestamps tie. The hand-back still gets its run, and only one."""
    calls, spawn = _spawned()
    monkeypatch.setattr(kb.time, "time", lambda: 1_800_000_000.0)
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="review me", assignee="dev")
        run_id = kb.claim_task(conn, tid).current_run_id
        assert kb.request_review(conn, tid, summary=f"Opened {PR_44}", expected_run_id=run_id)
        review = kb.claim_review_task(conn, tid).current_run_id
        kb.add_comment(conn, tid, author="reviewer", body=f"Findings on {PR_44}")
        assert kb.request_changes(conn, tid, reason="fix the test", expected_run_id=review)[0]
        assert _status(conn, tid) == "ready"
        kbd.dispatch_once(conn, spawn_fn=spawn)
        assert calls == [tid]

        with kb.write_txn(conn):  # that run dies without finishing: the hand-back is spent
            conn.execute("UPDATE tasks SET status='ready', current_run_id=NULL, claim_lock=NULL, "
                         "claim_expires=NULL, worker_pid=NULL WHERE id=?", (tid,))
        assert kbd.check_respawn_guard(conn, tid) == "active_pr"
