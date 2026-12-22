"""Fork-only: an operator Stop (``needs_input``, no run id) parks queued work until an explicit resume."""
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(home))
    kb.init_db()
    with kbc.connect_closing() as conn:
        yield conn


@pytest.mark.parametrize("queued_status", ["ready", "todo", "scheduled", "review"])
def test_stop_parks_queued_work_until_an_explicit_resume(board, queued_status):
    parent = kb.create_task(board, title="Upstream work", assignee="worker")
    task_id = kb.create_task(board, title="Queued assignment", assignee="worker",
                             parents=(parent,) if queued_status == "todo" else ())
    if queued_status == "scheduled":
        assert kb.schedule_task(board, task_id, reason="Later")
    elif queued_status == "review":
        assert kb.request_review(board, task_id, summary="Ready for review", reviewer="reviewer")
    assert kb.get_task(board, task_id).status == queued_status
    assert kb.block_task(board, task_id, reason="Stop queued work", kind="needs_input")
    assert kb.get_task(board, task_id).status == "blocked"
    kb.recompute_ready(board)
    assert kb.get_task(board, task_id).status == "blocked"
    assert kb.unblock_task(board, task_id)
    resumed_status = queued_status if queued_status in ("todo", "review") else "ready"
    assert kb.get_task(board, task_id).status == resumed_status


@pytest.mark.parametrize("queued_status", ["todo", "scheduled", "review"])
def test_only_an_operator_stop_parks_queued_work(board, queued_status):
    parent = kb.create_task(board, title="Upstream work", assignee="worker")
    task_id = kb.create_task(board, title="Queued assignment", assignee="worker",
                             parents=(parent,) if queued_status == "todo" else ())
    if queued_status == "scheduled":
        assert kb.schedule_task(board, task_id, reason="Later")
    elif queued_status == "review":
        assert kb.request_review(board, task_id, summary="Ready for review", reviewer="reviewer")
    assert not kb.block_task(board, task_id, reason="Not a Stop", kind="capability")
    assert kb.get_task(board, task_id).status == queued_status
