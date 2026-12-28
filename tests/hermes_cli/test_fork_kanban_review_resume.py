"""A review that parked (on CI) and was handed back can still send the work back.

The handback runs on an unassigned card with no live run: ``schedule`` ->
unassign -> ``unblock`` -> ``request_review``. The new ``review_requested``
event must keep the earlier handoff's implementer, or ``request_changes`` refuses.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc

PAIRS = pytest.mark.parametrize(("implementer", "reviewer"), [("dev", "dev"), ("dev", "critic")])


@pytest.fixture
def conn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    import hermes_cli.profiles as profmod

    monkeypatch.setattr(profmod, "profile_exists", lambda name: True)
    kb.init_db()
    with kbc.connect() as connection:
        yield connection


def _in_review(conn, implementer: str, reviewer: str) -> str:
    tid = kb.create_task(conn, title="change", assignee=implementer)
    run = kb.claim_task(conn, tid)
    assert kb.request_review(conn, tid, reviewer=reviewer, expected_run_id=run.current_run_id)
    return tid


def _park_and_unblock(conn, tid: str) -> None:
    """The reviewer's CI wait, up to the point where review is requested again."""
    run = kb.claim_review_task(conn, tid)
    assert kb.schedule_task(conn, tid, reason="CI gate: example", expected_run_id=run.current_run_id)
    assert kb.assign_task(conn, tid, None)
    assert kb.unblock_task(conn, tid)


@PAIRS
@pytest.mark.parametrize("waits", [1, 2])
def test_resumed_review_sends_work_back_to_the_implementer(conn, implementer, reviewer, waits):
    tid = _in_review(conn, implementer, reviewer)
    for _ in range(waits):
        _park_and_unblock(conn, tid)
        assert kb.request_review(conn, tid, summary="resumed", reviewer=reviewer)
    run = kb.claim_review_task(conn, tid)

    ok, detail = kb.request_changes(conn, tid, reason="fix it", expected_run_id=run.current_run_id)

    assert (ok, detail) == (True, implementer)
    task = kb.get_task(conn, tid)
    assert (task.status, task.assignee) == ("ready", implementer)


@PAIRS
def test_stop_during_the_resume_wins(conn, implementer, reviewer):
    tid = _in_review(conn, implementer, reviewer)
    _park_and_unblock(conn, tid)
    assert kb.block_task(conn, tid, reason="Stopped", kind="needs_input")

    assert not kb.request_review(conn, tid, summary="resumed", reviewer=reviewer)
    assert kb.get_task(conn, tid).status == "blocked"


def test_handoff_that_never_had_an_implementer_is_still_refused(conn):
    tid = kb.create_task(conn, title="review only", assignee="critic")
    assert kb.request_review(conn, tid, reviewer="critic")
    _park_and_unblock(conn, tid)
    assert kb.request_review(conn, tid, summary="resumed", reviewer="critic")
    run = kb.claim_review_task(conn, tid)

    ok, detail = kb.request_changes(conn, tid, reason="fix it", expected_run_id=run.current_run_id)

    assert (ok, detail) == (False, "review handoff has no valid implementer provenance")
