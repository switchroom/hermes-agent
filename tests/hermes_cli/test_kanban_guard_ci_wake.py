"""A card the ``active_pr`` guard holds is released once when its PR's CI finishes, or when the
owner requeued it without knowing how the run ended.

Real incident (12 Dec, Nous sync #5): the card's worker opened a PR, the gateway restarted, the card
was requeued (crash 08:03), the PR's exact-head CI failed at 08:12, and nothing woke the card until an
operator lifted it at 09:40. The guard exists so a SECOND worker cannot duplicate the PR; the run that
owns the PR must not be stranded behind it.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_pr_state as prs

PR_URL = "https://github.com/example/repo/pull/364"
PR_COMMENT = f"Opened {PR_URL}, CI running."
UNKNOWN_NOTE = "owner admission settled unknown"
BASE = int(time.time()) - 3600  # 12 Dec 07:51 maps to BASE; offsets are minutes after it


def at(hh: int, mm: int) -> int:
    """Epoch for 12 Dec hh:mm on a clock where 07:51 is BASE."""
    return BASE + (hh * 60 + mm - (7 * 60 + 51)) * 60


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
    monkeypatch.setattr(prs, "fetch_pr_closed", lambda owner, repo, number: False)  # PR stays open
    prs.clear_cache()
    kb.init_db()
    yield home
    prs.clear_cache()


@pytest.fixture
def ci(monkeypatch: pytest.MonkeyPatch) -> dict:
    """PR number -> epoch its exact-head CI finished (absent: still running)."""
    finished: dict[int, int] = {}
    monkeypatch.setattr(prs, "fetch_ci_finished_at", lambda owner, repo, number: finished.get(number))
    return finished


def _spawned():
    calls: list[str] = []
    return calls, lambda task, workspace, board=None: calls.append(task.id)


def _stamp_last_event(conn, tid, when):
    with kb.write_txn(conn):
        conn.execute("UPDATE task_events SET created_at = ? WHERE id = (SELECT MAX(id) FROM task_events WHERE task_id = ?)",
                     (when, tid))


def _claim(conn, tid, when):
    run_id = kb.claim_task(conn, tid).current_run_id
    with kb.write_txn(conn):
        conn.execute("UPDATE task_events SET created_at = ? WHERE task_id = ? AND kind = 'claimed' "
                     "AND id = (SELECT MAX(id) FROM task_events WHERE task_id = ? AND kind = 'claimed')",
                     (when, tid, tid))
    return run_id


def _comment_pr(conn, tid, when):
    kb.add_comment(conn, tid, author="dev", body=PR_COMMENT)
    with kb.write_txn(conn):
        conn.execute("UPDATE task_comments SET created_at = ? WHERE task_id = ?", (when, tid))


def _crash(conn, tid, run_id, when, **payload):
    with kb.write_txn(conn):
        conn.execute("UPDATE task_runs SET outcome='crashed', status='failed', ended_at=? WHERE id=?", (when, run_id))
        kb._append_event(conn, tid, "crashed", payload or None, run_id=run_id)
        conn.execute("UPDATE tasks SET status='ready', current_run_id=NULL, claim_lock=NULL, "
                     "claim_expires=NULL, worker_pid=NULL WHERE id=?", (tid,))
    _stamp_last_event(conn, tid, when)


def _latest_run(conn, tid):
    return conn.execute("SELECT id FROM task_runs WHERE task_id=? ORDER BY id DESC LIMIT 1", (tid,)).fetchone()[0]


def _parked_card(conn, *, crash_at=at(8, 3), **crash_payload):
    """Worker claims at 07:51, opens the PR, and is requeued at ``crash_at``."""
    tid = kb.create_task(conn, title="sync", assignee="dev")
    run_id = _claim(conn, tid, at(7, 51))
    _comment_pr(conn, tid, at(7, 54))
    _crash(conn, tid, run_id, crash_at, pid=1, **crash_payload)
    return tid


def test_a_failed_ci_run_releases_the_parked_card_once(kanban_home, ci):
    calls, spawn = _spawned()
    with kbc.connect() as conn:
        tid = _parked_card(conn)
        assert kbd.check_respawn_guard(conn, tid) == "active_pr"  # 08:03: held, CI still running

        ci[364] = at(8, 12)  # CI fails
        prs.clear_cache()
        assert kbd.check_respawn_guard(conn, tid) is None
        kbd.dispatch_once(conn, spawn_fn=spawn)
        assert calls == [tid]

        # The next claim is newer than that CI finish: a crash now is guarded again.
        _crash(conn, tid, _latest_run(conn, tid), int(time.time()), pid=2)
        prs.clear_cache()
        assert kbd.check_respawn_guard(conn, tid) == "active_pr"
        kbd.dispatch_once(conn, spawn_fn=spawn)
        assert calls == [tid]


def test_a_successful_ci_run_releases_the_card_too_and_a_new_finish_releases_again(kanban_home, ci):
    calls, spawn = _spawned()
    with kbc.connect() as conn:
        tid = _parked_card(conn)
        ci[364] = at(8, 12)
        assert kbd.check_respawn_guard(conn, tid) is None
        kbd.dispatch_once(conn, spawn_fn=spawn)
        assert calls == [tid]
        _crash(conn, tid, _latest_run(conn, tid), int(time.time()), pid=2)
        prs.clear_cache()
        assert kbd.check_respawn_guard(conn, tid) == "active_pr"

        ci[364] = int(time.time()) + 5  # the owner pushed a fix; the new head's CI finishes later
        prs.clear_cache()
        assert kbd.check_respawn_guard(conn, tid) is None


def test_unfinished_or_stale_ci_keeps_the_guard(kanban_home, ci):
    with kbc.connect() as conn:
        tid = _parked_card(conn)
        assert kbd.check_respawn_guard(conn, tid) == "active_pr"  # no CI result
        ci[364] = at(7, 40)  # finished before the run even claimed the card
        prs.clear_cache()
        assert kbd.check_respawn_guard(conn, tid) == "active_pr"


def test_a_card_that_never_ran_is_not_woken_by_someone_elses_pr(kanban_home, ci):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="other", assignee="dev")
        _comment_pr(conn, tid, at(7, 54))
        ci[364] = at(8, 12)
        assert kbd.check_respawn_guard(conn, tid) == "active_pr"


def test_an_unknown_outcome_requeue_resumes_once(kanban_home, ci):
    calls, spawn = _spawned()
    with kbc.connect() as conn:
        tid = _parked_card(conn, attempt_note=UNKNOWN_NOTE)
        assert kbd.check_respawn_guard(conn, tid) is None
        kbd.dispatch_once(conn, spawn_fn=spawn)
        assert calls == [tid]

        _crash(conn, tid, _latest_run(conn, tid), int(time.time()), pid=2)  # ordinary: spent
        assert kbd.check_respawn_guard(conn, tid) == "active_pr"


def test_an_unknown_outcome_reclaim_resumes_once(kanban_home, ci):
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="sync", assignee="dev")
        run_id = _claim(conn, tid, at(7, 51))
        _comment_pr(conn, tid, at(7, 54))
        with kb.write_txn(conn):
            conn.execute("UPDATE task_runs SET outcome='reclaimed', status='reclaimed', ended_at=?, error=? WHERE id=?",
                         (at(8, 3), f"stale_lock=x [{UNKNOWN_NOTE}]", run_id))
            kb._append_event(conn, tid, "reclaimed", {"stale_lock": "x"}, run_id=run_id)
            conn.execute("UPDATE tasks SET status='ready', current_run_id=NULL, claim_lock=NULL WHERE id=?", (tid,))
        _stamp_last_event(conn, tid, at(8, 3))
        assert kbd.check_respawn_guard(conn, tid) is None


def test_an_interrupted_settle_is_not_an_unknown_outcome(kanban_home, ci):
    with kbc.connect() as conn:
        tid = _parked_card(conn, attempt_note="owner admission settled interrupted")
        assert kbd.check_respawn_guard(conn, tid) == "active_pr"


def test_a_worker_quoting_the_unknown_note_does_not_lift_the_guard(kanban_home, ci):
    quote = f"I read '{UNKNOWN_NOTE}' as a requeue"
    with kbc.connect() as conn:
        tid = _parked_card(conn, attempt_note="owner admission settled interrupted", worker_output=quote)
        assert kbd.check_respawn_guard(conn, tid) == "active_pr"


def test_a_worker_quote_without_an_attempt_note_does_not_lift_the_guard(kanban_home, ci):
    with kbc.connect() as conn:
        tid = _parked_card(conn, worker_output=f"... {UNKNOWN_NOTE} ...")
        assert kbd.check_respawn_guard(conn, tid) == "active_pr"


def test_a_reclaimed_run_quoting_the_note_after_worker_output_stays_held(kanban_home, ci):
    from hermes_cli.kanban_db_dispatch import WORKER_OUTPUT_SEP
    with kbc.connect() as conn:
        tid = kb.create_task(conn, title="sync", assignee="dev")
        run_id = _claim(conn, tid, at(7, 51))
        _comment_pr(conn, tid, at(7, 54))
        with kb.write_txn(conn):
            conn.execute("UPDATE task_runs SET outcome='reclaimed', status='reclaimed', ended_at=?, error=? WHERE id=?",
                         (at(8, 3), f"stale_lock=x{WORKER_OUTPUT_SEP}quoting [{UNKNOWN_NOTE}]", run_id))
            kb._append_event(conn, tid, "reclaimed", {"stale_lock": "x"}, run_id=run_id)
            conn.execute("UPDATE tasks SET status='ready', current_run_id=NULL, claim_lock=NULL WHERE id=?", (tid,))
        _stamp_last_event(conn, tid, at(8, 3))
        assert kbd.check_respawn_guard(conn, tid) == "active_pr"


def test_12_dec_sequence_is_released_when_ci_fails_not_at_the_operator_lift(kanban_home, ci):
    """Crash 08:03, CI failed 08:12, the card used to wait until 09:40."""
    calls, spawn = _spawned()
    with kbc.connect() as conn:
        tid = _parked_card(conn, crash_at=at(8, 3))
        assert kbd.check_respawn_guard(conn, tid) == "active_pr"
        kbd.dispatch_once(conn, spawn_fn=spawn)
        assert calls == []  # 08:05 tick: held, CI running

        ci[364] = at(8, 12)  # 08:12 CI failed
        prs.clear_cache()
        kbd.dispatch_once(conn, spawn_fn=spawn)
        assert calls == [tid]  # woken on the first tick after CI finished
        events = [r["kind"] for r in conn.execute("SELECT kind FROM task_events WHERE task_id = ? ORDER BY id", (tid,))]
        assert events.count("claimed") == 2


def test_12_dec_interrupted_crash_resumes_immediately(kanban_home, ci):
    with kbc.connect() as conn:
        tid = _parked_card(conn, owner_interrupted=True, attempt_note="owner admission settled interrupted")
        assert kbd.check_respawn_guard(conn, tid) is None


def test_pr_state_reads_ci_finish_from_the_exact_head(monkeypatch):
    docs = {
        "/pulls/9": {"state": "open", "head": {"sha": "abc123"}},
        "/commits/abc123/check-runs": {"total_count": 2, "check_runs": [
            {"status": "completed", "conclusion": "failure", "completed_at": "2026-12-12T08:12:00Z"},
            {"status": "completed", "conclusion": "success", "completed_at": "2026-12-12T08:05:00Z"}]},
    }
    monkeypatch.setattr(prs, "_get_json", lambda url, what: next((v for k, v in docs.items() if k in url), None))
    assert prs.fetch_ci_finished_at("o", "r", 9) == int(
        __import__("datetime").datetime(2026, 12, 12, 8, 12, tzinfo=__import__("datetime").timezone.utc).timestamp())


@pytest.mark.parametrize("checks", [
    {"total_count": 2, "check_runs": [{"status": "completed", "completed_at": "2026-12-12T08:12:00Z"},
                                      {"status": "in_progress", "completed_at": None}]},
    {"total_count": 0, "check_runs": []},
    {"total_count": 150, "check_runs": [{"status": "completed", "completed_at": "2026-12-12T08:12:00Z"}]},
    None,
])
def test_pr_state_fails_closed_on_unfinished_missing_or_paged_ci(monkeypatch, checks):
    docs = {"/pulls/9": {"state": "open", "head": {"sha": "abc123"}}, "/commits/abc123/check-runs": checks}
    monkeypatch.setattr(prs, "_get_json", lambda url, what: next((v for k, v in docs.items() if k in url), None))
    assert prs.fetch_ci_finished_at("o", "r", 9) is None
