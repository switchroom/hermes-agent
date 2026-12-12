"""Fork-only assertions moved out of the upstream test module (FS-3c-4D)."""

import subprocess
import sys

import pytest

from agent.secret_sources import onepassword as op
from tests.agent.test_onepassword_secrets import _clean_op_env, _reset_caches  # noqa: F401 -- upstream autouse fixtures


@pytest.mark.platforms("linux")
def test_op_child_env_disables_dbus_autolaunch_when_headless(monkeypatch):
    """Headless Linux children must not let libdbus autolaunch a daemon."""
    for name in ("DBUS_SESSION_BUS_ADDRESS", "DISPLAY", "WAYLAND_DISPLAY"):
        monkeypatch.delenv(name, raising=False)

    env = op._op_child_env("")

    assert env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/nonexistent"
    child = subprocess.run(
        [sys.executable, "-c", "import os; print(os.environ['DBUS_SESSION_BUS_ADDRESS'])"],
        env=env, check=True, capture_output=True, text=True,
    )
    assert child.stdout.strip() == "unix:path=/nonexistent"


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("session_variable", ["DISPLAY", "WAYLAND_DISPLAY"])
def test_op_child_env_does_not_override_graphical_session(monkeypatch, session_variable):
    monkeypatch.delenv("DBUS_SESSION_BUS_ADDRESS", raising=False)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setenv(session_variable, ":1")

    env = op._op_child_env("")

    assert "DBUS_SESSION_BUS_ADDRESS" not in env


@pytest.mark.platforms("linux")
def test_op_child_env_preserves_explicit_dbus_bus(monkeypatch):
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1000/bus")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)

    env = op._op_child_env("")

    assert env["DBUS_SESSION_BUS_ADDRESS"] == "unix:path=/run/user/1000/bus"
