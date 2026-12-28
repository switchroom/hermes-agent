"""Delegate worktree isolation is opt-in (HF-898).

A child with terminal and write tools and no ``repo_root`` starts in the
parent's workspace, as upstream does. An explicit ``repo_root`` (or the
``delegation.worktree_isolation`` flag) gives it its own linked worktree.
A gateway chat's own ``cd`` keeps holding across commands.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.delegation_context import delegated_child_context
from agent.subagents import spawn
from agent.subagents.child_run import _ChildRun
from approval.context import reset_current_session_key, set_current_session_key
from tools.terminal_tool import (
    _container_alias_lock,
    _container_aliases,
    clear_session_cwd,
    get_session_cwd,
    record_session_cwd,
    terminal_tool,
)

SESSION_KEY = "agent:main:slack:channel"
SESSION_ID = "20261205_000000_parent"


def _git(args, cwd: Path) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True, encoding="utf-8").stdout.strip()


def _make_repo(root: Path) -> Path:
    repo = root / "repo"
    repo.mkdir()
    _git(["init", "-q", "-b", "main"], repo)
    _git(["config", "user.email", "test@test"], repo)
    _git(["config", "user.name", "Test"], repo)
    (repo / "README.md").write_text("hello\n", encoding="utf-8")
    _git(["add", "-A"], repo)
    _git(["commit", "-q", "-m", "seed"], repo)
    return repo


@pytest.fixture
def gateway_parent(tmp_path, monkeypatch):
    """A gateway parent whose shell ``cd``-ed into a checkout (recorded under the platform key)."""
    repo = _make_repo(tmp_path)
    configured = tmp_path / "configured"
    configured.mkdir()
    monkeypatch.setenv("TERMINAL_CWD", str(configured))
    monkeypatch.setattr("agent.subagents.child_run._get_worktree_isolation", lambda: False)
    monkeypatch.setattr("agent.subagents.worktree.local_backend_active", lambda: True)
    record_session_cwd(SESSION_KEY, str(repo))
    token = set_current_session_key(SESSION_KEY)
    children: list[str] = []
    yield SimpleNamespace(repo=repo, children=children, agent=SimpleNamespace(
        _current_task_id=SESSION_ID, session_id=SESSION_ID, cwd=str(configured),
    ))
    reset_current_session_key(token)
    for key in (SESSION_KEY, SESSION_ID, *children):
        clear_session_cwd(key)
    with _container_alias_lock:
        for child_id in children:
            _container_aliases.pop(child_id, None)


def _seed_child(parent, subagent_id: str, *, repo_root=None) -> _ChildRun:
    child = SimpleNamespace(
        tool_progress_callback=None,
        valid_tool_names={"terminal", "execute_code", "write_file", "patch"},
        _delegate_repo_root=spawn._explicit_repo_root(repo_root),
    )
    run = _ChildRun(child, parent.agent, 0, "goal", subagent_id, None)
    run.seed_workspace()
    parent.children.append(run.child_task_id)
    return run


def _pwd(task_id: str) -> str:
    with delegated_child_context():
        result = json.loads(terminal_tool("pwd", task_id=task_id))
    assert result["exit_code"] == 0, result
    return result["output"].strip()


def test_coding_delegate_without_repo_root_starts_in_parent_workspace(gateway_parent):
    run = _seed_child(gateway_parent, "sa-shared")

    assert run.worktree_info is None
    assert not (gateway_parent.repo / ".worktrees").exists()
    assert get_session_cwd(run.child_task_id) == str(gateway_parent.repo)
    assert _pwd(run.child_task_id) == str(gateway_parent.repo)


def test_explicit_repo_root_isolates_in_a_linked_worktree(gateway_parent, tmp_path):
    other = tmp_path / "elsewhere"
    other.mkdir()
    record_session_cwd(SESSION_KEY, str(other))  # the parent need not stand in the checkout
    run = _seed_child(gateway_parent, "sa-isolated", repo_root=str(gateway_parent.repo))

    wt = Path(run.worktree_info["path"])
    assert wt.is_dir() and wt != gateway_parent.repo
    assert Path(run.worktree_info["repo_root"]).resolve() == gateway_parent.repo.resolve()
    # A linked worktree sharing the repo's object store, not a clone.
    assert _git(["rev-parse", "--path-format=absolute", "--git-dir"], wt) != _git(
        ["rev-parse", "--path-format=absolute", "--git-common-dir"], wt)
    assert _pwd(run.child_task_id) == str(wt)
    assert get_session_cwd(SESSION_KEY) == str(other)


def test_explicit_repo_root_that_is_not_a_checkout_is_a_named_error(tmp_path):
    with pytest.raises(ValueError, match="repo_root is not a git checkout"):
        spawn._explicit_repo_root(str(tmp_path))
    assert spawn._explicit_repo_root(None) is None
    assert spawn._explicit_repo_root("  ") is None


def test_gateway_session_keeps_its_cd_state(tmp_path, monkeypatch):
    """Without a delegate, a gateway chat's ``cd`` holds for the next command (upstream cwd_key)."""
    start = tmp_path / "start"
    (start / "sub").mkdir(parents=True)
    monkeypatch.setenv("TERMINAL_CWD", str(start))
    token = set_current_session_key(SESSION_KEY)
    try:
        moved = json.loads(terminal_tool(f"cd {start / 'sub'} && pwd", task_id=SESSION_ID))
        assert moved["exit_code"] == 0, moved
        after = json.loads(terminal_tool("pwd", task_id=SESSION_ID))
        assert after["output"].strip() == str(start / "sub")
        assert get_session_cwd(SESSION_KEY) == str(start / "sub")
    finally:
        reset_current_session_key(token)
        clear_session_cwd(SESSION_KEY)
        clear_session_cwd(SESSION_ID)


def test_child_cd_does_not_move_the_gateway_parent(gateway_parent):
    run = _seed_child(gateway_parent, "sa-cd")
    (gateway_parent.repo / "sub").mkdir()

    with delegated_child_context():
        moved = json.loads(terminal_tool("cd sub && pwd", task_id=run.child_task_id))
    assert moved["output"].strip() == str(gateway_parent.repo / "sub")
    assert get_session_cwd(SESSION_KEY) == str(gateway_parent.repo)
    assert get_session_cwd(run.child_task_id) == str(gateway_parent.repo / "sub")


def _build_batch(task):
    """The spawn path ``delegate_task`` takes for one task, with the child agent itself a stand-in."""
    from unittest.mock import MagicMock, patch

    from tests.tools.test_delegate import _make_mock_parent
    route = SimpleNamespace(
        error=None, routing_cfg={}, reasoning_effort=None, profile_home=None, report=lambda: None,
        creds={"provider": None, "base_url": None, "api_key": None, "api_mode": None,
               "request_overrides": None, "command": None, "args": None, "model": None})
    with patch("run_agent.AIAgent", return_value=MagicMock()):
        return spawn._build_children(
            [task], [None], [route], top_role="leaf", max_iterations=1,
            parent_agent=_make_mock_parent(depth=0), live_deleg_id=None, live_writers=[])


def test_a_tasks_repo_root_reaches_its_child_and_a_wrong_one_fails_the_spawn(tmp_path):
    from tools.delegate_task_tool import DELEGATE_TASK_SCHEMA
    task_fields = DELEGATE_TASK_SCHEMA["parameters"]["properties"]["tasks"]["items"]["properties"]
    assert "repo_root" in task_fields  # the model can ask for it

    repo = _make_repo(tmp_path)
    children, error = _build_batch({"goal": "g", "repo_root": str(repo)})
    assert error is None
    assert Path(children[0][2]._delegate_repo_root).resolve() == repo.resolve()

    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()
    children, error = _build_batch({"goal": "g", "repo_root": str(not_a_repo)})
    assert children == [] and "repo_root is not a git checkout" in error
