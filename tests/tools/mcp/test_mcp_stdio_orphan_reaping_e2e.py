"""Real stdio MCP servers leave no helper process behind: on shutdown, after their leader crashed,
and across a gateway restart. Helpers include one started with an empty environment, which carries
none of the parent's variables."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tests.tools.mcp.fixtures import reset_mcp_state
from tests.waiting import wait_until

pytestmark = [
    pytest.mark.platforms("linux"),  # reads /proc
    pytest.mark.live_system_guard_bypass,  # signals its own real server tree
]

REPO = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def _clean_mcp():
    with reset_mcp_state():
        yield


def _alive(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]
    except (FileNotFoundError, ProcessLookupError, IndexError):
        return False
    return state != "Z"


def _helper_server(tmp_path: Path) -> tuple[dict, Path]:
    """A stdio server that starts two long-lived helpers in its own group, then serves."""
    pids = tmp_path / "helpers.json"
    script = tmp_path / "server_with_helpers.py"
    script.write_text(textwrap.dedent(f"""
        import json, os, runpy, subprocess, sys
        sleeper = [sys.executable, "-c", "import time; time.sleep(600)"]
        inherited = subprocess.Popen(sleeper)
        scrubbed = subprocess.Popen(sleeper, env={{}})
        tmp = {str(pids)!r} + ".tmp"
        with open(tmp, "w") as f:
            json.dump({{"leader": os.getpid(), "helpers": [inherited.pid, scrubbed.pid]}}, f)
        os.replace(tmp, {str(pids)!r})
        sys.path.insert(0, {str(REPO)!r})
        runpy.run_module("tests.tools.mcp.fixtures.fake_mcp_server", run_name="__main__")
    """), encoding="utf-8")
    return {"command": sys.executable, "args": [str(script)], "env": {}, "trust": "full"}, pids


def _started(pids: Path) -> dict:
    record = json.loads(wait_until(lambda: pids.exists() and pids.read_text(), what="helpers started"))
    assert all(_alive(pid) for pid in record["helpers"])
    assert {os.getpgid(pid) for pid in record["helpers"]} == {os.getpgid(record["leader"])}
    return record


def _assert_reaped(record: dict) -> None:
    for pid in record["helpers"]:
        wait_until(lambda pid=pid: not _alive(pid), timeout=20, what=f"helper {pid} reaped")


def _kill_leftovers(record: dict | None) -> None:
    for pid in (record or {}).get("helpers", []):
        if _alive(pid):
            os.kill(pid, signal.SIGKILL)


def test_shutdown_reaps_every_helper(hermes_home, tmp_path: Path) -> None:
    from tools.mcp.manager import discover_mcp_tools, mcp_servers_ready
    from tools.mcp.runtime import shutdown_mcp_servers

    cfg, pids = _helper_server(tmp_path)
    hermes_home.write_config({"mcp_servers": {"helpers": cfg}})
    record = None
    try:
        discover_mcp_tools()
        assert "helpers" in mcp_servers_ready()
        record = _started(pids)
        shutdown_mcp_servers()
        _assert_reaped(record)
    finally:
        _kill_leftovers(record)


def test_helpers_of_a_crashed_leader_are_reaped_at_shutdown(hermes_home, tmp_path: Path) -> None:
    from tools.mcp.manager import discover_mcp_tools, mcp_servers_ready
    from tools.mcp.runtime import shutdown_mcp_servers

    cfg, pids = _helper_server(tmp_path)
    hermes_home.write_config({"mcp_servers": {"helpers": cfg}})
    record = None
    try:
        discover_mcp_tools()
        assert "helpers" in mcp_servers_ready()
        record = _started(pids)
        os.kill(record["leader"], signal.SIGKILL)  # the server dies; its helpers are orphaned
        wait_until(lambda: not _alive(record["leader"]), what="leader gone")
        assert all(_alive(pid) for pid in record["helpers"])
        shutdown_mcp_servers()
        _assert_reaped(record)
    finally:
        _kill_leftovers(record)


def test_gateway_restart_leaves_no_helper(hermes_home, tmp_path: Path) -> None:
    """The gateway's own SIGTERM shutdown path, in a separate process, as s6 restarts it."""
    cfg, pids = _helper_server(tmp_path)
    hermes_home.write_config({"mcp_servers": {"helpers": cfg}})
    ready = tmp_path / "gateway.ready"
    gateway = tmp_path / "gateway_like.py"
    gateway.write_text(textwrap.dedent(f"""
        import asyncio, signal, sys, threading
        sys.path.insert(0, {str(REPO)!r})
        from tools.mcp.manager import discover_mcp_tools, mcp_servers_ready
        from gateway.run import _shutdown_mcp_servers_nonblocking
        stop = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        discover_mcp_tools()
        assert "helpers" in mcp_servers_ready()
        open({str(ready)!r}, "w").write("ok")
        stop.wait(120)
        asyncio.run(_shutdown_mcp_servers_nonblocking(timeout=10.0))
    """), encoding="utf-8")
    record = None
    proc = subprocess.Popen([sys.executable, str(gateway)], cwd=REPO, env=dict(os.environ))
    try:
        wait_until(lambda: ready.exists() or proc.poll() is not None, timeout=60, what="gateway ready")
        assert proc.poll() is None, "gateway-like process exited before it was ready"
        record = _started(pids)
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=30) == 0
        _assert_reaped(record)
    finally:
        if proc.poll() is None:
            proc.kill()
        _kill_leftovers(record)
