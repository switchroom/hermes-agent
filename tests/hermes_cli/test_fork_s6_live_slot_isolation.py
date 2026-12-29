"""Neither this suite nor a foreign ``HERMES_HOME`` may reach the container's live gateway slots.

Safe to run against code that lacks the fix: every writer is either stubbed or only reached after an
assertion that the service directory is a disposable one.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from hermes_cli import service_manager as sm

_LIVE_SCANDIR = Path("/run/hermes-service")


def test_the_suite_points_every_s6_writer_at_a_disposable_scandir(tmp_path):
    manager_dir = sm.S6ServiceManager().scandir
    boot_dir = Path(os.environ.get("S6_PROFILE_GATEWAY_SCANDIR", str(_LIVE_SCANDIR)))

    assert manager_dir.is_relative_to(tmp_path)
    assert boot_dir.is_relative_to(tmp_path)


def test_default_manager_follows_a_redirected_scandir(monkeypatch, tmp_path):
    fake = tmp_path / "fake-scandir"
    monkeypatch.setattr(sm, "S6_DYNAMIC_SCANDIR", fake)

    assert sm.S6ServiceManager().scandir == fake


def test_registering_a_profile_writes_only_the_disposable_scandir(monkeypatch, tmp_path):
    from hermes_cli import profiles

    scandir = sm.S6ServiceManager().scandir
    assert scandir.is_relative_to(tmp_path)  # must hold before anything is allowed to write
    scandir.mkdir(exist_ok=True)
    monkeypatch.setattr(sm, "detect_service_manager", lambda: "s6")
    monkeypatch.setattr(sm.S6ServiceManager, "_s6", staticmethod(
        lambda cmd, *args, **kwargs: type("Done", (), {"returncode": 0, "stderr": "", "stdout": ""})()))

    profiles._maybe_register_gateway_service("coder")

    assert (scandir / "gateway-coder" / "run").is_file()


@pytest.fixture
def container_root(monkeypatch, tmp_path):
    """An s6 container whose slots run under ``<tmp>/container``."""
    root = tmp_path / "container"
    root.mkdir()
    contenv = tmp_path / "container_environment_HERMES_HOME"
    contenv.write_text(f"{root}\n", encoding="utf-8")
    monkeypatch.setattr(sm, "_S6_CONTAINER_HERMES_HOME", contenv)
    monkeypatch.setattr(sm, "detect_service_manager", lambda: "s6")
    return root


@pytest.mark.parametrize("served", [True, False])
def test_migrate_sees_s6_only_from_a_home_the_container_serves(monkeypatch, tmp_path, container_root, served):
    from hermes_cli import gateway as gw

    monkeypatch.setenv("HERMES_HOME", str(container_root if served else tmp_path / "foreign"))

    assert gw._running_under_s6() is served


@pytest.mark.parametrize("served", [True, False])
def test_manager_touches_live_slots_only_for_a_served_home(monkeypatch, tmp_path, container_root, served):
    """Every caller goes through the manager, ``import --keep-host`` and ``gateway migrate`` included."""
    live = tmp_path / "live-scandir"  # stand-in for /run/hermes-service
    (live / "gateway-default").mkdir(parents=True)
    monkeypatch.setattr(sm, "S6_DYNAMIC_SCANDIR", live)
    monkeypatch.setenv("HERMES_HOME", str(container_root if served else tmp_path / "foreign"))
    calls: list[str] = []

    def fake_s6(cmd, *args, **kwargs):
        calls.append(cmd)
        return type("Done", (), {"returncode": 0, "stderr": "", "stdout": "true"})()

    monkeypatch.setattr(sm.S6ServiceManager, "_s6", staticmethod(fake_s6))
    monkeypatch.setattr(sm, "_write_gateway_desired_state", lambda *args: None)
    manager = sm.S6ServiceManager()
    assert manager.scandir == live  # must hold before anything is allowed to write

    assert manager.is_running("gateway-default") is served
    writes = [lambda: manager.start("gateway-default"), lambda: manager.restart("gateway-default"),
              lambda: manager.register_profile_gateway("coder"),
              lambda: manager.unregister_profile_gateway("default")]
    if served:
        writes[0]()
        assert calls == ["s6-svstat", "s6-svc"]
        return
    for write in writes + [lambda: manager.stop("gateway-default")]:
        with pytest.raises(sm.S6Error):
            write()
    assert calls == []
    assert sorted(p.name for p in live.iterdir()) == ["gateway-default"]
