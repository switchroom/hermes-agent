"""Tests: ``kanban.worker_nice`` lowers the CPU priority of spawned Kanban workers."""

from __future__ import annotations

import os
import subprocess

import pytest

from tests.hermes_cli.test_kanban_worker_terminal_cwd import _make_task


def _spawn(monkeypatch, tmp_path, worker_nice) -> list:
    """Run ``_default_spawn`` with a fake Popen; return the (which, pid, nice) setpriority calls."""
    root = tmp_path / ".hermes"
    (root / "profiles" / "w").mkdir(parents=True)
    body = "toolsets:\n  - kanban\n"
    if worker_nice is not None:
        body += f"kanban:\n  worker_nice: {worker_nice}\n"
    (root / "profiles" / "w" / "config.yaml").write_text(body, encoding="utf-8")
    (root / "config.yaml").write_text(body, encoding="utf-8")
    monkeypatch.setenv("HERMES_HOME", str(root))

    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_dispatch as kbd

    monkeypatch.setattr(kbd, "_resolve_hermes_argv", lambda: ["hermes"])

    class FakeProc:
        pid = 4242

    monkeypatch.setattr(subprocess, "Popen", lambda cmd, *a, **kw: FakeProc())
    calls: list = []
    monkeypatch.setattr(os, "setpriority", lambda which, pid, n: calls.append((which, pid, n)))
    ws = tmp_path / "ws"
    ws.mkdir()
    kbd._default_spawn(_make_task(kb), str(ws))
    return calls


def test_worker_nice_default_is_unchanged():
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    assert DEFAULT_CONFIG["kanban"]["worker_nice"] == 0


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("value", [None, 0])
def test_unset_leaves_worker_priority_alone(monkeypatch, tmp_path, value):
    assert _spawn(monkeypatch, tmp_path, value) == []


@pytest.mark.platforms("posix")
def test_worker_nice_reniced_worker(monkeypatch, tmp_path):
    assert _spawn(monkeypatch, tmp_path, 10) == [(os.PRIO_PGRP, 4242, 10)]


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("value", [25, -5, "abc", True])
def test_invalid_value_is_ignored(monkeypatch, tmp_path, value):
    assert _spawn(monkeypatch, tmp_path, value) == []


@pytest.mark.platforms("linux")
def test_real_child_inherits_niceness():
    from hermes_cli.kanban_worker_priority import apply_worker_nice

    proc = subprocess.Popen(["sleep", "30"], start_new_session=True)
    try:
        assert apply_worker_nice(proc.pid, {"worker_nice": 10}) == 10
        assert os.getpriority(os.PRIO_PROCESS, proc.pid) == 10  # the group leader is the child
    finally:
        proc.kill()
        proc.wait()


@pytest.mark.platforms("posix")
def test_refused_setpriority_is_ignored(monkeypatch):
    from hermes_cli.kanban_worker_priority import apply_worker_nice

    def refuse(*_):
        raise PermissionError

    monkeypatch.setattr(os, "setpriority", refuse)
    assert apply_worker_nice(1, {"worker_nice": 10}) == 0
