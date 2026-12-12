"""Tests for worktree workspace teardown at task completion/archive.

Covers the ownership gap where kanban ``worktree`` workspaces were never
reaped by anything: ``_cleanup_workspace`` preserved them by design, the CLI
startup pruner explicitly skips ``t_*`` worktrees ("dispatcher-driven
lifecycle"), and ``kanban gc`` only swept scratch. A completed or archived
task's linked worktree is now removed when — and only when — it provably
holds no work: clean working tree and every commit reachable from a
remote-tracking ref. Any doubt preserves the worktree.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_workspace as kbw
from hermes_cli import kanban_db_connect as kbc


def _git(*args: str, cwd: str | None = None) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, f"git {' '.join(args)} failed: {result.stderr}"
    return result.stdout


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def kanban_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A project repo with a remote whose history is fully pushed."""
    origin = tmp_path / "origin.git"
    _git("init", "--bare", str(origin))
    project = tmp_path / "project"
    _git("clone", str(origin), str(project))
    _git("-C", str(project), "config", "user.email", "t@example.com")
    _git("-C", str(project), "config", "user.name", "t")
    (project / "README.md").write_text("hello\n", encoding="utf-8")
    _git("-C", str(project), "add", "README.md")
    _git("-C", str(project), "commit", "-m", "init")
    _git("-C", str(project), "push", "origin", "HEAD")
    return project


def _make_worktree(repo: Path, task_id: str, branch: str | None = None) -> Path:
    target = repo / ".worktrees" / task_id
    kbw._ensure_git_worktree(repo, target, branch or f"wt/{task_id}")
    return target


def _branch_exists(repo: Path, branch: str) -> bool:
    out = _git("-C", str(repo), "branch", "--list", branch)
    return bool(out.strip())


# ---------------------------------------------------------------------------
# _cleanup_worktree_workspace unit behavior
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Lifecycle integration: complete / archive / deferred parents
# ---------------------------------------------------------------------------


def _worktree_task(conn, repo: Path, title: str = "wt-task") -> tuple[str, Path]:
    tid = kb.create_task(conn, title=title, assignee="worker")
    wt = _make_worktree(repo, tid)
    with kb.write_txn(conn):
        conn.execute(
            "UPDATE tasks SET workspace_kind='worktree', workspace_path=?, "
            "branch_name=? WHERE id=?",
            (str(wt), f"wt/{tid}", tid),
        )
    return tid, wt


def _running_scratch_parent(conn, title: str = "parent") -> tuple[str, Path]:
    tid = kb.create_task(conn, title=title)
    assert kb.claim_task(conn, tid) is not None  # -> running
    ws = Path(kbw.resolve_workspace(kb.get_task(conn, tid)))
    kbw.set_workspace_path(conn, tid, ws)
    return tid, ws


def _worker_completes(monkeypatch: pytest.MonkeyPatch, tid: str, ws: Path) -> None:
    """Complete ``tid`` the way a dispatched worker does: its own task and run
    pinned in the env, its cwd inside its workspace, through the tool handler."""
    import json

    from tools import kanban_tools as kt

    with kbc.connect_closing() as conn:
        run_id = kb.get_task(conn, tid).current_run_id
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run_id))
    monkeypatch.chdir(ws)
    out = json.loads(kt._handle_complete({"summary": f"{tid} done"}))
    assert out.get("ok") is True, out


def test_review_chain_reaps_every_scratch_workspace(
    kanban_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HF-750: implement -> cold review -> follow-up, each worker filing its
    successor before it completes. The middle card completes while its own child
    is live, and that deferral used to return before the parent sweep, so the
    first card's scratch was never removed (#135782)."""
    monkeypatch.setenv("HERMES_PROFILE", "worker")
    with kbc.connect_closing() as conn:
        a, ws_a = _running_scratch_parent(conn, title="implement")
        b = kb.create_task(conn, title="cold review", assignee="worker", parents=[a])
    _worker_completes(monkeypatch, a, ws_a)
    assert ws_a.is_dir()  # the reviewer still needs the handoff files

    with kbc.connect_closing() as conn:
        assert kb.claim_task(conn, b) is not None
        ws_b = Path(kbw.resolve_workspace(kb.get_task(conn, b)))
        kbw.set_workspace_path(conn, b, ws_b)
        c = kb.create_task(conn, title="follow-up", assignee="worker", parents=[b])
    _worker_completes(monkeypatch, b, ws_b)
    assert ws_b.is_dir()  # deferred: the follow-up is live
    assert not ws_a.exists(), "the implement card's last child is done; its scratch must go"

    with kbc.connect_closing() as conn:
        assert kb.claim_task(conn, c) is not None
        ws_c = Path(kbw.resolve_workspace(kb.get_task(conn, c)))
        kbw.set_workspace_path(conn, c, ws_c)
    _worker_completes(monkeypatch, c, ws_c)
    assert not ws_b.exists() and not ws_c.exists()
