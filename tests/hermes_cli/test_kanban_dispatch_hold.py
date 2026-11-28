"""Kanban dispatch hold (HF-865): pause new cards on a Hermes home while running ones finish.

A self-restart of an agent waits for its board to go idle. Before the hold, new cards kept
starting, so the board never drained. With a hold engaged the dispatcher still reclaims and
promotes on every tick but claims nothing, the pause shows on the board, and the next tick
after a release (or the hold's expiry) starts work again.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_dispatch_hold as hold


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_KANBAN_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def spawns(monkeypatch):
    calls: list[str] = []

    def fake_spawn(task, workspace, board=None):
        calls.append(task.id)
        return 4242

    monkeypatch.setattr(kbd, "_system_memory_sample", dict)  # no memory-pressure noise
    return calls, fake_spawn


def test_sentinel_lives_beside_the_dispatcher_lock(kanban_home):
    assert hold.sentinel_path() == kb.kanban_home() / "kanban" / "DISPATCH_HOLD"


def test_held_dispatcher_starts_nothing_and_resumes_after_release(kanban_home, all_assignees_spawnable, spawns):
    calls, fake_spawn = spawns
    hold.engage("Klanker restart pending", holder="rollout:test", ttl_seconds=3600)
    with kbc.connect() as conn:
        first = kb.create_task(conn, title="a", assignee="alice")
        kb.create_task(conn, title="b", assignee="alice")
        res = kbd.dispatch_once(conn, spawn_fn=fake_spawn)
        assert not calls and not res.spawned
        assert res.dispatch_hold["reason"] == "Klanker restart pending"
        assert res.dispatch_hold["holder"] == "rollout:test"
        assert kb.get_task(conn, first).status == "ready"  # deferred, not dropped
        assert "dispatch_hold=1" in kbd.describe_suppression([res])
        assert kbd.describe_hold([res]).startswith("New work is paused: Klanker restart pending")

    assert hold.release(holder="rollout:test") is True
    with kbc.connect() as conn:
        res = kbd.dispatch_once(conn, spawn_fn=fake_spawn)
    assert res.dispatch_hold is None
    assert len(calls) == 2 and kbd.describe_hold([res]) == ""


def test_held_dispatcher_still_reclaims_and_promotes(kanban_home, all_assignees_spawnable, spawns):
    """The board must still drain: crashed workers are released and finished parents
    promote their children; only the spawn step is skipped."""
    calls, fake_spawn = spawns
    with kbc.connect() as conn:
        parent = kb.create_task(conn, title="parent", assignee="alice")
        child = kb.create_task(conn, title="child", assignee="alice", parents=[parent])
        kb.complete_task(conn, parent, summary="done")
        crashed = kb.create_task(conn, title="crashed", assignee="bob")
        host = kb._claimer_id().split(":", 1)[0]
        kb.claim_task(conn, crashed, claimer=f"{host}:w70011")
        conn.execute("UPDATE tasks SET worker_pid=?, worker_started_at=NULL, started_at=? WHERE id=?",
                     (70011, int(time.time()) - 120, crashed))
        conn.commit()
    hold.engage("restart pending", holder="rollout:test")
    with kbc.connect() as conn:
        res = kbd.dispatch_once(conn, spawn_fn=fake_spawn)
        assert res.dispatch_hold is not None and not calls
        assert kb.get_task(conn, child).status == "ready"
        assert crashed in res.crashed  # the dead worker's card is released, so the board drains
        assert kb.get_task(conn, crashed).status == "ready"


def test_a_hold_past_its_expiry_lapses(kanban_home, all_assignees_spawnable, spawns):
    calls, fake_spawn = spawns
    then = datetime.now(UTC) - timedelta(hours=2)
    hold.engage("old restart", holder="rollout:dead", ttl_seconds=60, now=then)
    assert hold.read_hold() is None
    assert hold.read_hold(now=then + timedelta(seconds=30)) is not None
    with kbc.connect() as conn:
        kb.create_task(conn, title="a", assignee="alice")
        res = kbd.dispatch_once(conn, spawn_fn=fake_spawn)
    assert res.dispatch_hold is None and len(calls) == 1


@pytest.mark.parametrize("body", [b"", b"not json", b"[1, 2]", b'{"expires_at": "soon"}'])
def test_an_unreadable_hold_still_holds_and_can_be_released(kanban_home, all_assignees_spawnable, spawns, body):
    calls, fake_spawn = spawns
    path = hold.sentinel_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    state = hold.read_hold()
    assert state is not None and state["readable"] is False
    assert "unreadable" in hold.describe(state)
    with kbc.connect() as conn:
        kb.create_task(conn, title="a", assignee="alice")
        assert kbd.dispatch_once(conn, spawn_fn=fake_spawn).dispatch_hold is not None
    assert not calls
    assert hold.release(holder="rollout:any") is True  # an unreadable hold has no owner to protect
    assert hold.read_hold() is None


def test_release_refuses_another_holders_hold(kanban_home):
    hold.engage("restart pending", holder="rollout:a")
    with pytest.raises(hold.HolderMismatch):
        hold.release(holder="rollout:b")
    assert hold.read_hold()["holder"] == "rollout:a"
    assert hold.release() is True  # an operator release without --holder always works
    assert hold.release() is False


def test_engage_is_atomic_and_bounded(kanban_home):
    state = hold.engage("x" * 1000, holder="h" * 500, ttl_seconds=90)
    assert len(state["reason"]) == hold.MAX_REASON_CHARS and len(state["holder"]) == hold.MAX_HOLDER_CHARS
    on_disk = json.loads(hold.sentinel_path().read_text(encoding="utf-8-sig"))
    assert on_disk["reason"] == state["reason"] and on_disk["expires_at"]
    assert not [p for p in hold.sentinel_path().parent.iterdir() if p.name.startswith(".DISPATCH_HOLD.")]
    with pytest.raises(ValueError):
        hold.engage("bad", ttl_seconds=0)


def test_cli_hold_shows_on_the_board_and_releases(kanban_home):
    with kbc.connect() as conn:
        kb.create_task(conn, title="waiting", assignee="alice")
    out = kc.run_slash('hold --reason "Klanker restart pending" --holder rollout:cli --ttl 600')
    assert "New work is paused: Klanker restart pending" in out and "Running cards continue" in out
    assert "New work is paused" in kc.run_slash("list")
    assert "New work is paused" in kc.run_slash("stats")
    status = json.loads(kc.run_slash("hold --status --json"))
    assert status["hold"]["holder"] == "rollout:cli" and status["hold"]["expires_at"]
    assert json.loads(kc.run_slash("stats --json"))["dispatch_hold"]["reason"] == "Klanker restart pending"
    refused = kc.run_slash("hold --release --holder someone-else")
    assert "not released" in refused and hold.read_hold() is not None
    released = json.loads(kc.run_slash("hold --release --holder rollout:cli --json"))
    assert released == {"released": True, "hold": None}
    assert "New work is paused" not in kc.run_slash("list")
    assert "Dispatch is not held." in kc.run_slash("hold --status")


def test_cli_dispatch_reports_the_hold(kanban_home, all_assignees_spawnable, monkeypatch):
    monkeypatch.setattr(kbd, "_system_memory_sample", dict)
    hold.engage("restart pending", holder="rollout:cli")
    with kbc.connect() as conn:
        kb.create_task(conn, title="a", assignee="alice")
    payload = json.loads(kc.run_slash("dispatch --dry-run --json"))
    assert payload["dispatch_hold"]["reason"] == "restart pending" and payload["spawned"] == []
    assert "New work is paused: restart pending" in kc.run_slash("dispatch --dry-run")


def test_dashboard_board_carries_the_hold(kanban_home):
    from plugins.kanban.dashboard import plugin_api

    def board():
        return plugin_api.get_board(tenant=None, include_archived=False, board="default",
                                    workflow_template_id=None, current_step_key=None)

    assert board()["dispatch_hold"] is None
    hold.engage("restart pending", holder="rollout:ui")
    banner = board()["dispatch_hold"]
    assert banner["holder"] == "rollout:ui" and banner["message"].startswith("New work is paused: restart pending")
    source = (Path(plugin_api.__file__).parent / "dist" / "index.js").read_text(encoding="utf-8-sig")
    assert "hermes-kanban-dispatch-hold" in source and "boardData.dispatch_hold" in source
