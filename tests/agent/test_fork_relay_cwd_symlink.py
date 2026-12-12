"""Fork-only assertions moved out of the upstream test module (FS-3c-4D)."""

import pytest

from agent import relay_cwd, runtime_cwd


@pytest.mark.platforms("posix")
def test_absolute_local_symlink_keeps_logical_cwd(tmp_path, monkeypatch):
    target = tmp_path / "project"
    target.mkdir()
    logical = tmp_path / "logical-project"
    logical.symlink_to(target, target_is_directory=True)
    monkeypatch.setattr(runtime_cwd, "scoped_session_cwd", lambda: None)
    monkeypatch.setattr(runtime_cwd, "resolve_agent_cwd", lambda: logical)
    monkeypatch.setattr("tools.terminal_tool.get_session_cwd", lambda _key: None)
    monkeypatch.setattr(
        "gateway.session_context.get_session_env", lambda _name, default: default
    )
    monkeypatch.setattr(
        "terminal_backends.terminal_scope.terminal_env", lambda _name, default: default
    )

    assert logical.resolve() == target
    assert relay_cwd.resolve_relay_scope_cwds(
        object(), "task-1", "session-1", "cli"
    ) == (str(logical), str(logical))
