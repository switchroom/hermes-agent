"""Fork-only: running_instance / CDP attach recovery with verified Chromium ownership.

Moved out of Nous's test_bot_desktop_browser.py; reuses its server and process fixtures."""
from __future__ import annotations

import json
import os
import socket
import subprocess

import pytest

from bots.desktop import runtime
from tests.browser import test_bot_desktop_browser as _nous

_devtools_server = _nous._devtools_server
_fake_running_instance = _nous._fake_running_instance
chromium_process = _nous.chromium_process


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("marker", [None, "not-a-port\n", "65536\n/devtools/browser/abc\n"])
def test_missing_or_corrupt_marker_recovers_only_the_owner_endpoint(tmp_path, chromium_process, marker):
    from browser import launcher

    server = _devtools_server()
    try:
        (tmp_path / "SingletonLock").symlink_to(f"{socket.gethostname()}-{os.getpid()}")
        if marker is not None:
            (tmp_path / "DevToolsActivePort").write_text(marker, encoding="utf-8")
        assert launcher.running_instance(str(tmp_path)) == (
            server.server_port, "/devtools/browser/abc", os.getpid())
        chromium_process["owns_listener"] = False
        assert launcher.running_instance(str(tmp_path)) is None
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("exe", ["/usr/bin/chromium", "/usr/bin/brave-browser", "/usr/bin/microsoft-edge"])
def test_supported_chromium_family_profiles_recover(tmp_path, chromium_process, exe):
    from browser import launcher

    server = _devtools_server()
    try:
        chromium_process["exe"] = exe
        (tmp_path / "SingletonLock").symlink_to(f"{socket.gethostname()}-{os.getpid()}")
        assert launcher.running_instance(str(tmp_path)) == (
            server.server_port, "/devtools/browser/abc", os.getpid())
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("change", ["wrong_exe", "wrong_profile", "wrong_uid", "other_listener"])
def test_recovery_refuses_unverified_profile_owner(tmp_path, chromium_process, change):
    from browser import launcher

    server = _devtools_server()
    try:
        (tmp_path / "SingletonLock").symlink_to(f"{socket.gethostname()}-{os.getpid()}")
        chromium_process.update({
            "wrong_exe": {"exe": "/usr/bin/python"},
            "wrong_profile": {"profile": str(tmp_path / "other")},
            "wrong_uid": {"uid": os.getuid() + 1},
            "other_listener": {"owns_listener": False},
        }[change])
        assert launcher.running_instance(str(tmp_path)) is None
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.platforms("linux")
def test_cdp_probe_rejects_proxy_redirect_and_foreign_endpoint(tmp_path, monkeypatch, chromium_process):
    from browser import launcher

    server = _devtools_server()
    try:
        _fake_running_instance(tmp_path, os.getpid(), server.server_port)
        monkeypatch.setenv("HTTP_PROXY", "http://foreign.example:1234")
        assert launcher.running_instance(str(tmp_path)) is not None
        server.endpoint = f"ws://127.0.0.1:{server.server_port}@foreign.example/devtools/browser/abc"
        assert launcher.running_instance(str(tmp_path)) is None
        server.endpoint = f"ws://127.0.0.1:{server.server_port}/devtools/browser/abc"
        server.redirect = True
        assert launcher.running_instance(str(tmp_path)) is None
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.platforms("linux")
@pytest.mark.parametrize("unverified", ["other_listener", "wrong_profile"])
def test_native_session_recovers_marker_loss_and_refuses_unverified_occupied_profile(
    tmp_path, monkeypatch, chromium_process, unverified,
):
    """The session route used by browser_exec inherits the launcher's safe attach decision."""
    from browser import session
    from browser import launcher
    from bots.desktop import placement

    server = _devtools_server()
    try:
        (tmp_path / "SingletonLock").symlink_to(f"{socket.gethostname()}-{os.getpid()}")
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
        monkeypatch.setattr(launcher, "_shared_state_dir", lambda _dir: None)
        monkeypatch.setattr(launcher, "_browsers", {})
        monkeypatch.setattr(launcher, "_procs", {})
        monkeypatch.setattr(runtime, "tool_placement", lambda: placement.GATEWAY)
        monkeypatch.setattr(session, "ensure_screen_for_headed_chromium", lambda: None)
        monkeypatch.setattr(session, "_bot_desktop_target", lambda: (
            f"profile:{tmp_path}", {"executable": "/usr/bin/chromium", "user_data_dir": str(tmp_path),
                                     "ephemeral": False}))
        monkeypatch.setattr(launcher, "_launch_owned", lambda *a, **k: pytest.fail("must not launch over a lock"))
        info = session._create_chromium_session("marker-recovery")
        assert info["cdp_url"] == f"ws://127.0.0.1:{server.server_port}/devtools/browser/abc"
        assert info["shared_profile"] is True

        launcher._browsers.clear()
        monkeypatch.setattr(launcher, "_UNRESPONSIVE_WAIT_S", 0)
        if unverified == "other_listener":
            chromium_process["owns_listener"] = False
            with pytest.raises(RuntimeError, match="in use by Chromium"):
                session._create_chromium_session("occupied")
        else:
            # The lock's live pid does not name this profile in its argv (a recycled pid, as upstream
            # treats it): the lock is stale and a launch takes it over, never a wait-then-refuse.
            chromium_process["profile"] = str(tmp_path / "other")
            launched = []
            monkeypatch.setattr(launcher, "_launch_owned", lambda *a, **k: launched.append(1) or (None, "stop here"))
            with pytest.raises(RuntimeError, match="stop here"):
                session._create_chromium_session("occupied")
            assert launched == [1]
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.platforms("linux")
def test_browser_exec_receives_recovered_native_cdp_and_refuses_unverified_owner(
    tmp_path, monkeypatch, chromium_process,
):
    from tools import browser_use_cli as bu_cli
    from browser import session
    from browser import launcher
    from browser import session_cloud as browser_session_cloud
    from browser import session_cdp as browser_session_cdp
    from browser import session_lifecycle as browser_session_lifecycle
    from browser import lightpanda as browser_lightpanda
    from browser import session_real_profile as browser_session_real_profile
    from bots.desktop import placement

    server = _devtools_server()
    try:
        (tmp_path / "SingletonLock").symlink_to(f"{socket.gethostname()}-{os.getpid()}")
        monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
        monkeypatch.setattr(launcher, "_shared_state_dir", lambda _dir: None)
        monkeypatch.setattr(launcher, "_browsers", {})
        monkeypatch.setattr(launcher, "_procs", {})
        monkeypatch.setattr(launcher, "_launch_owned", lambda *a, **k: pytest.fail("occupied profile relaunched"))
        monkeypatch.setattr(runtime, "tool_placement", lambda: placement.GATEWAY)
        monkeypatch.setattr(session, "ensure_screen_for_headed_chromium", lambda: None)
        monkeypatch.setattr(session, "_bot_desktop_target", lambda: (
            f"profile:{tmp_path}", {"executable": "/usr/bin/chromium", "user_data_dir": str(tmp_path),
                                     "ephemeral": False}))
        for name in ("_active_sessions", "_session_last_activity", "_session_owner_homes", "_cleanup_failures"):
            monkeypatch.setattr(session, name, {})
        monkeypatch.setattr(browser_session_lifecycle, "start_cleanup_thread", lambda: None)
        monkeypatch.setattr(browser_session_cdp, "get_cdp_override", lambda: "")
        monkeypatch.setattr(browser_session_cloud, "get_cloud_provider", lambda: None)
        monkeypatch.setattr(browser_session_cloud, "use_real_profile", lambda: False)
        monkeypatch.setattr(browser_session_real_profile, "real_profile_cdp", lambda: (None, None))
        monkeypatch.setattr(browser_lightpanda, "using_lightpanda_engine", lambda: False)
        monkeypatch.setattr(session, "run_fenced", lambda _info, dispatch: dispatch())
        monkeypatch.setattr(bu_cli, "_find_cli", lambda: ["browser-use"])
        monkeypatch.setattr(bu_cli, "_base_subprocess_env", dict)
        monkeypatch.setattr(bu_cli, "_read_browser_cfg", dict)
        monkeypatch.setattr(bu_cli, "_live_generation", lambda: 0)
        monkeypatch.setattr(bu_cli, "_attach_vault_supervisor", lambda *a: None)
        monkeypatch.setattr(bu_cli, "_workspace_dir", lambda _task: None)
        monkeypatch.setattr(bu_cli, "_driven_daemons", {})
        monkeypatch.setattr(bu_cli, "_exec_route_is_sidecar", {})
        harness_envs = []

        def harness(_cmd, _code, env, _timeout):
            harness_envs.append(dict(env))
            return subprocess.CompletedProcess([], 0, "ran", "")

        monkeypatch.setattr(bu_cli, "_run_cli_killing_process_group", harness)
        assert json.loads(bu_cli.browser_exec("print(1)", session="recovered"))["success"] is True
        assert harness_envs[0]["BU_CDP_WS"] == (
            f"ws://127.0.0.1:{server.server_port}/devtools/browser/abc")

        launcher._browsers.clear()
        chromium_process["owns_listener"] = False
        monkeypatch.setattr(launcher, "_UNRESPONSIVE_WAIT_S", 0)
        refused = json.loads(bu_cli.browser_exec("print(1)", session="unverified"))
        assert "in use by Chromium" in refused["error"]
        assert len(harness_envs) == 1
    finally:
        server.shutdown()
        server.server_close()
