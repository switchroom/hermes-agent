"""Stdio MCP launch env: the per-spawn ownership marker rides on top of the filtered env.

The fork adds ``HERMES_INTERNAL_MCP_SPAWN_ID`` so the orphan reaper can prove group membership.
Adding it must not widen what a child MCP server sees: when no filtered env is resolved, upstream
passed ``env=None`` and the MCP SDK spawned with its own default set, never the parent's whole
``os.environ`` (which carries the gateway's credentials).
"""

import os
from unittest.mock import AsyncMock, patch

import pytest

from tools.mcp import connection
from tools.mcp.runtime import _SPAWN_MARKER_ENV


class _Captured(Exception):
    pass


async def _launch_env_for(safe_env):
    captured = {}

    def capture(**kwargs):
        captured.update(kwargs)
        raise _Captured

    task = connection.MCPServerTask("envprobe")
    with patch.object(connection, "_ensure_mcp_sdk", return_value=True), \
         patch.object(connection, "_connect_inputs", return_value=(["probe-cmd", safe_env, None], set())), \
         patch.object(connection, "_preflight_stdio_command", AsyncMock(return_value=("probe-cmd", []))), \
         patch.object(connection, "StdioServerParameters", side_effect=capture), \
         patch("tools.context.require_host_feature"):
        with pytest.raises(_Captured):
            await task._run_stdio({"command": "probe-cmd"})
    return captured["env"]


@pytest.mark.asyncio
async def test_unresolved_env_does_not_inherit_parent_environ():
    with patch.dict(os.environ, {"HF900_PARENT_SECRET": "must-not-leak"}):
        env = await _launch_env_for(None)
    assert "HF900_PARENT_SECRET" not in env
    assert set(env) == {_SPAWN_MARKER_ENV}
    assert env[_SPAWN_MARKER_ENV]


@pytest.mark.asyncio
async def test_filtered_env_is_kept_and_only_the_marker_is_added():
    with patch.dict(os.environ, {"HF900_PARENT_SECRET": "must-not-leak"}):
        env = await _launch_env_for({"PATH": "/usr/bin", "SERVER_TOKEN": "configured"})
    assert env.pop(_SPAWN_MARKER_ENV)
    assert env == {"PATH": "/usr/bin", "SERVER_TOKEN": "configured"}


@pytest.mark.asyncio
async def test_each_spawn_gets_its_own_marker():
    first = await _launch_env_for({})
    second = await _launch_env_for({})
    assert first[_SPAWN_MARKER_ENV] != second[_SPAWN_MARKER_ENV]
