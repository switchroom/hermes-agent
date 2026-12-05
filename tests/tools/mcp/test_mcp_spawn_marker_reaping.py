"""Stdio MCP orphan reaping with per-spawn ownership markers (fork house fix).

A dead leader's numeric PGID can be recycled, so the reaper signals only group members that carry
the original spawn's ``HERMES_INTERNAL_MCP_SPAWN_ID`` marker, through pidfds. Ported from
``test_mcp_stability.py`` when upstream collapsed the per-file mocked MCP suites.
"""

import os
import signal
from unittest.mock import patch

import pytest

from tools.mcp.models import get_runtime_store


class TestStdioPgroupReaping:
    """_kill_orphaned_mcp_children reaps via killpg when a pgid is tracked."""

    def _reset_state(self):
        from tools.mcp.runtime import (
            _orphan_stdio_pid_servers, _orphan_stdio_pids, _stdio_pgids, _stdio_pids,
            _stdio_spawn_markers, _stdio_starttimes)
        with get_runtime_store().lock:
            _stdio_pids.clear()
            _orphan_stdio_pids.clear()
            _orphan_stdio_pid_servers.clear()
            _stdio_pgids.clear()
            _stdio_starttimes.clear()
            _stdio_spawn_markers.clear()

    def test_kill_orphaned_skips_recycled_pid(self):
        """PID-reuse guard (#43044): a recycled PID (start-time changed) is NOT signalled.

        Regression test: once an MCP child exits and is reaped, the kernel can
        recycle its PID/PGID onto an unrelated process group.  The sweep must
        not signal the stale number, or it kills a stranger (observed: a desktop
        browser whose session leader reused a dead MCP child's PID).
        """
        from tools.mcp.runtime import (
            _kill_orphaned_mcp_children, _orphan_stdio_pids, _stdio_pgids, _stdio_starttimes)

        self._reset_state()
        fake_pid = 454545
        with get_runtime_store().lock:
            _orphan_stdio_pids.add(fake_pid)
            _stdio_pgids[fake_pid] = fake_pid
            _stdio_starttimes[fake_pid] = 111111  # recorded at spawn

        # Current start time differs -> PID was recycled -> guard must skip.
        with patch("tools.mcp.runtime._leader_start_time", return_value=222222), \
             patch("os.killpg") as mock_killpg, \
             patch("os.kill") as mock_kill, \
             patch("gateway.status._pid_exists", return_value=True), \
             patch("tools.mcp.runtime.time.sleep"):
            _kill_orphaned_mcp_children()

        assert not [call for call in mock_killpg.call_args_list if call.args[1] != 0]
        mock_kill.assert_not_called()

    def test_kill_orphaned_signals_when_start_time_matches(self):
        """The orphan IS signalled when its leader start-time still matches."""
        from tools.mcp.runtime import (
            _kill_orphaned_mcp_children, _orphan_stdio_pids, _stdio_pgids, _stdio_starttimes)

        self._reset_state()
        fake_pid = 464646
        with get_runtime_store().lock:
            _orphan_stdio_pids.add(fake_pid)
            _stdio_pgids[fake_pid] = fake_pid
            _stdio_starttimes[fake_pid] = 333333

        with patch("tools.mcp.runtime._leader_start_time", return_value=333333), \
             patch("os.killpg") as mock_killpg, \
             patch("gateway.status._pid_exists", return_value=False), \
             patch("tools.mcp.runtime.time.sleep"):
            _kill_orphaned_mcp_children()

        mock_killpg.assert_any_call(fake_pid, signal.SIGTERM)

    def test_kill_orphaned_signals_group_after_leader_exits(self):
        """A dead leader's marked descendants get TERM and KILL through stable pidfds."""
        from tools.mcp.runtime import (
            _kill_orphaned_mcp_children, _orphan_stdio_pids, _stdio_pgids,
            _stdio_spawn_markers, _stdio_starttimes)

        self._reset_state()
        fake_pid = 484848
        with get_runtime_store().lock:
            _orphan_stdio_pids.add(fake_pid)
            _stdio_pgids[fake_pid] = fake_pid
            _stdio_starttimes[fake_pid] = 444444
            _stdio_spawn_markers[fake_pid] = "original-spawn"

        with patch("tools.mcp.runtime._leader_start_time", return_value=None), \
             patch("os.killpg") as mock_killpg, \
             patch("tools.mcp.runtime._marked_group_pids", return_value=[fake_pid + 1]), \
             patch("tools.mcp.runtime._signal_marked_group") as mock_signal_marked, \
             patch("gateway.status._pid_exists", return_value=False), \
             patch("tools.mcp.runtime.time.sleep"):
            _kill_orphaned_mcp_children()

        mock_signal_marked.assert_any_call(fake_pid, "original-spawn", signal.SIGTERM)
        mock_signal_marked.assert_any_call(fake_pid, "original-spawn", signal.SIGKILL)
        mock_killpg.assert_not_called()

    def test_dead_recycled_group_without_marker_is_not_signalled(self):
        """An unrelated group with the same PGID and no spawn marker is skipped."""
        from tools.mcp.runtime import (
            _kill_orphaned_mcp_children, _orphan_stdio_pids, _stdio_pgids,
            _stdio_spawn_markers, _stdio_starttimes)

        self._reset_state()
        fake_pid = 484849
        with get_runtime_store().lock:
            _orphan_stdio_pids.add(fake_pid)
            _stdio_pgids[fake_pid] = fake_pid
            _stdio_starttimes[fake_pid] = 444444
            _stdio_spawn_markers[fake_pid] = "old-spawn"
        with patch("tools.mcp.runtime._leader_start_time", return_value=None), \
             patch("tools.mcp.runtime._marked_group_pids", return_value=[]), \
             patch("tools.mcp.runtime._signal_marked_group") as mock_signal_marked, \
             patch("os.killpg") as mock_killpg, \
             patch("gateway.status._pid_exists", return_value=False), \
             patch("tools.mcp.runtime.time.sleep"):
            _kill_orphaned_mcp_children()
        mock_signal_marked.assert_called_once_with(fake_pid, "old-spawn", signal.SIGTERM)
        mock_killpg.assert_not_called()

    def test_kill_orphaned_without_baseline_keeps_legacy_behaviour(self):
        """No recorded start time (macOS / capture raced exit) -> best-effort killpg."""
        from tools.mcp.runtime import (
            _kill_orphaned_mcp_children, _orphan_stdio_pids, _stdio_pgids, _stdio_starttimes)

        self._reset_state()
        fake_pid = 474747
        with get_runtime_store().lock:
            _orphan_stdio_pids.add(fake_pid)
            _stdio_pgids[fake_pid] = fake_pid
            # No _stdio_starttimes entry.

        with patch("os.killpg") as mock_killpg, \
             patch("gateway.status._pid_exists", return_value=False), \
             patch("tools.mcp.runtime.time.sleep"):
            _kill_orphaned_mcp_children()

        mock_killpg.assert_any_call(fake_pid, signal.SIGTERM)


    def test_killpg_used_when_pgid_tracked(self, monkeypatch):
        """SIGTERM and SIGKILL route through killpg when pgid is known."""
        from tools.mcp.runtime import _kill_orphaned_mcp_children, _orphan_stdio_pids, _stdio_pgids

        self._reset_state()
        fake_pid = 525252
        fake_pgid = 525252  # session leader: pgid == pid
        with get_runtime_store().lock:
            _orphan_stdio_pids.add(fake_pid)
            _stdio_pgids[fake_pid] = fake_pgid

        fake_sigkill = 9
        monkeypatch.setattr(signal, "SIGKILL", fake_sigkill, raising=False)

        # Ensure os.killpg exists on this platform for the test to make sense;
        # the production fallback path is covered by the per-pid tests above.
        if not hasattr(os, "killpg"):
            pytest.skip("os.killpg not available on this platform")

        with patch("os.killpg") as mock_killpg, \
             patch("os.kill") as mock_kill, \
             patch("gateway.status._pid_exists", return_value=True), \
             patch("time.sleep"):
            _kill_orphaned_mcp_children()

        # Both phases should have used killpg (pgroup reach), not per-pid kill.
        mock_killpg.assert_any_call(fake_pgid, signal.SIGTERM)
        mock_killpg.assert_any_call(fake_pgid, fake_sigkill)
        assert mock_killpg.call_count == 2
        mock_kill.assert_not_called()

        with get_runtime_store().lock:
            assert fake_pid not in _orphan_stdio_pids
            assert fake_pid not in _stdio_pgids

    def test_killpg_skipped_when_pgid_matches_gateway_own_pgroup(self, monkeypatch):
        """#47134: when a tracked MCP child shares the gateway's OWN process
        group, killpg(pgid) would signal the gateway itself and crash it.
        The guard must skip killpg for that pgid and fall through to per-pid
        os.kill instead."""
        from tools.mcp.runtime import _kill_orphaned_mcp_children, _orphan_stdio_pids, _stdio_pgids

        if not hasattr(os, "killpg") or not hasattr(os, "getpgrp"):
            pytest.skip("os.killpg/os.getpgrp not available on this platform")

        self._reset_state()
        gateway_pgid = 424242
        fake_pid = 717171  # a child pid that resolves to the gateway's pgid
        other_pid = 818181  # a normal child in its OWN (non-gateway) group
        other_pgid = 818181
        with get_runtime_store().lock:
            _orphan_stdio_pids.add(fake_pid)
            _stdio_pgids[fake_pid] = gateway_pgid  # == gateway's own pgid
            _orphan_stdio_pids.add(other_pid)
            _stdio_pgids[other_pid] = other_pgid  # distinct group → killpg OK

        fake_sigkill = 9
        monkeypatch.setattr(signal, "SIGKILL", fake_sigkill, raising=False)

        with patch("os.getpgrp", return_value=gateway_pgid), \
             patch("os.killpg") as mock_killpg, \
             patch("os.kill") as mock_kill, \
             patch("gateway.status._pid_exists", return_value=True), \
             patch("time.sleep"):
            _kill_orphaned_mcp_children()

        # killpg must NEVER be called for the gateway's own pgid (would self-kill).
        killpg_pgids = [call.args[0] for call in mock_killpg.call_args_list]
        assert gateway_pgid not in killpg_pgids, (
            "killpg was called with the gateway's own pgid — self-kill (#47134)"
        )
        # The shared-pgid child must be reaped via per-pid kill instead.
        mock_kill.assert_any_call(fake_pid, signal.SIGTERM)
        mock_kill.assert_any_call(fake_pid, fake_sigkill)
        # NEGATIVE CONTROL: a child in a DISTINCT group must STILL use killpg —
        # the guard must skip only the gateway's own group, not all pgids.
        assert other_pgid in killpg_pgids, (
            "killpg must still be used for a non-gateway pgid (guard too broad)"
        )


    def test_no_pgid_uses_per_pid_kill(self, monkeypatch):
        """When no pgid is recorded (e.g. Windows), fall back to os.kill."""
        from tools.mcp.runtime import _kill_orphaned_mcp_children, _orphan_stdio_pids

        self._reset_state()
        fake_pid = 747474
        with get_runtime_store().lock:
            _orphan_stdio_pids.add(fake_pid)
            # No entry in _stdio_pgids.

        with patch("os.kill") as mock_kill, \
             patch("gateway.status._pid_exists", return_value=False), \
             patch("time.sleep"):
            # killpg may or may not exist; either way the no-pgid path skips it.
            _kill_orphaned_mcp_children()

        mock_kill.assert_any_call(fake_pid, signal.SIGTERM)

        with get_runtime_store().lock:
            assert fake_pid not in _orphan_stdio_pids

    @pytest.mark.live_system_guard_bypass
    @pytest.mark.platforms("posix")
    def test_grandchild_reaped_via_pgroup(self, tmp_path):
        """End-to-end: an exited leader's TERM-ignoring grandchild is reaped by pidfd.

        Mirrors issue #23799: a stdio MCP wrapper (parent) launches a long-lived
        helper subprocess (grandchild) in the same process group, then the
        wrapper exits while the grandchild keeps running. The marked descendant
        ignores SIGTERM, so the reap must reach it through a verified pidfd and
        escalate to SIGKILL without trusting a recyclable PGID.

        Marked ``live_system_guard_bypass`` because this test genuinely needs
        real signal delivery to its own subprocess tree (the conftest guard
        only knows the test's *initial* children; the spawned tree here is
        outside that allowlist).
        """
        import subprocess
        import sys
        import time as _time

        if not sys.platform.startswith("linux") or not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
            pytest.skip("verified orphan signalling requires Linux pidfds")

        psutil = pytest.importorskip("psutil")

        # Grandchild: sleep forever, write its pid then wait.  The pid file
        # is written to a temp path and os.replace()d into place so the
        # polling reader below can never observe a created-but-empty file
        # (CI flake: int('') ValueError when the reader won the race between
        # open('w') creating the file and write() filling it).
        grandchild_pid_file = tmp_path / "grandchild.pid"
        grandchild_script = tmp_path / "grandchild.py"
        grandchild_script.write_text(
            "import os, signal, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            f"tmp = {str(grandchild_pid_file)!r} + '.tmp'\n"
            "with open(tmp, 'w') as f:\n"
            "    f.write(str(os.getpid()))\n"
            f"os.replace(tmp, {str(grandchild_pid_file)!r})\n"
            "while True:\n"
            "    time.sleep(0.5)\n"
        )

        # Parent: spawn grandchild, exit when stdin closes (without killing it).
        parent_script = tmp_path / "parent.py"
        parent_script.write_text(
            "import subprocess, sys\n"
            f"subprocess.Popen([sys.executable, {str(grandchild_script)!r}])\n"
            "sys.stdin.read()\n"
            # Parent exits — grandchild reparents to init.
        )

        # Spawn parent in its own session (mirrors stdio_client behaviour).
        from tools.mcp.runtime import _SPAWN_MARKER_ENV, _leader_start_time
        marker = "e2e-" + tmp_path.name
        parent = subprocess.Popen(
            [sys.executable, str(parent_script)],
            stdin=subprocess.PIPE,
            start_new_session=True,
            env={**os.environ, _SPAWN_MARKER_ENV: marker},
        )
        parent_pgid = os.getpgid(parent.pid)
        parent_start = _leader_start_time(parent.pid)
        assert parent_start is not None
        parent.stdin.close()
        # Wait for parent to exit and grandchild to spin up.
        parent.wait(timeout=15)
        deadline = _time.time() + 15  # fresh CPython spinup dilates under CI load
        while _time.time() < deadline and not grandchild_pid_file.exists():
            _time.sleep(0.05)
        assert grandchild_pid_file.exists(), "grandchild did not start"
        grandchild_pid = int(grandchild_pid_file.read_text().strip())

        # Sanity: grandchild is alive and shares the parent's pgid.
        assert psutil.pid_exists(grandchild_pid)
        assert os.getpgid(grandchild_pid) == parent_pgid

        # Drive the reaper: register the parent pid + pgid + start baseline as an orphan.
        from tools.mcp.runtime import (
            _kill_orphaned_mcp_children, _orphan_stdio_pid_servers, _orphan_stdio_pids,
            _stdio_pgids, _stdio_pids, _stdio_spawn_markers, _stdio_starttimes)
        with get_runtime_store().lock:
            _stdio_pids.clear()
            _orphan_stdio_pids.clear()
            _orphan_stdio_pid_servers.clear()
            _stdio_pgids.clear()
            _stdio_starttimes.clear()
            _stdio_spawn_markers.clear()
            _orphan_stdio_pids.add(parent.pid)
            _orphan_stdio_pid_servers[parent.pid] = "orphan"
            _stdio_pgids[parent.pid] = parent_pgid
            _stdio_starttimes[parent.pid] = parent_start
            _stdio_spawn_markers[parent.pid] = marker
        try:
            _kill_orphaned_mcp_children()
            # SIGTERM is ignored, so only the SIGKILL pass can have reaped it.
            deadline = _time.time() + 10
            def _alive() -> bool:
                try:
                    # 'dead' = mid-reap (exited), not a survivor.
                    return psutil.Process(grandchild_pid).status() not in (
                        psutil.STATUS_ZOMBIE, psutil.STATUS_DEAD)
                except psutil.NoSuchProcess:
                    return False
            while _time.time() < deadline and _alive():
                _time.sleep(0.05)
            survived = _alive()
        finally:
            try:
                os.kill(grandchild_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        assert not survived, "grandchild survived marked pidfd reaping"
        # Grandchild should be gone — SIGKILL via its verified pidfd reached it.
        deadline = _time.time() + 10
        while _time.time() < deadline and psutil.pid_exists(grandchild_pid):
            _time.sleep(0.05)
        assert not psutil.pid_exists(grandchild_pid), (
            "grandchild survived marked pidfd reaping (issue #23799 regression)"
        )

    @pytest.mark.live_system_guard_bypass
    def test_dead_recycled_group_does_not_kill_unrelated_descendant(self, tmp_path):
        """A group with a different spawn marker survives a stale dead-leader sweep."""
        import subprocess
        import sys
        import time as _time

        if not sys.platform.startswith("linux") or not hasattr(os, "pidfd_open"):
            pytest.skip("group identity check uses Linux /proc and pidfds")
        from tools.mcp.runtime import (
            _SPAWN_MARKER_ENV, _kill_orphaned_mcp_children, _orphan_stdio_pids,
            _stdio_pgids, _stdio_spawn_markers, _stdio_starttimes)

        child_pid_file = tmp_path / "unrelated.pid"
        parent_script = tmp_path / "unrelated_parent.py"
        parent_script.write_text(
            "import os, subprocess, sys\n"
            f"child = subprocess.Popen([sys.executable, '-c', "
            "'import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)'])\n"
            f"open({str(child_pid_file)!r}, 'w').write(str(child.pid))\n"
        )
        parent = subprocess.Popen(
            [sys.executable, str(parent_script)], start_new_session=True,
            env={**os.environ, _SPAWN_MARKER_ENV: "unrelated-new-spawn"},
        )
        pgid = os.getpgid(parent.pid)
        parent.wait(timeout=15)
        deadline = _time.monotonic() + 15
        while not child_pid_file.exists() and _time.monotonic() < deadline:
            _time.sleep(0.05)
        child_pid = int(child_pid_file.read_text())
        self._reset_state()
        with get_runtime_store().lock:
            _orphan_stdio_pids.add(parent.pid)
            _stdio_pgids[parent.pid] = pgid
            _stdio_starttimes[parent.pid] = 12345
            _stdio_spawn_markers[parent.pid] = "original-old-spawn"
        try:
            _kill_orphaned_mcp_children()
            assert os.getpgid(child_pid) == pgid, "unrelated descendant was signalled"
        finally:
            try:
                os.kill(child_pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
