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
def test_keep_host_restore_pauses_only_a_slot_serving_its_home(monkeypatch, tmp_path, container_root, served):
    from hermes_cli.backup_keep_host import policy

    monkeypatch.setattr(policy, "detect_service_manager", lambda: "s6")
    monkeypatch.setattr(policy, "get_service_manager",
                        lambda: type("Up", (), {"is_running": lambda self, name: True})())

    slot = policy._s6_slot(container_root if served else tmp_path / "foreign")

    assert slot == ("gateway-default" if served else None)


@pytest.mark.parametrize("served", [True, False])
def test_boot_reconcile_writes_the_live_scandir_only_for_the_container_home(
    monkeypatch, tmp_path, container_root, served,
):
    from hermes_cli import container_boot

    calls: list[Path] = []
    monkeypatch.setattr(container_boot, "_read_container_argv", lambda: ())
    monkeypatch.setattr(container_boot, "reconcile_profile_gateways",
                        lambda **kwargs: calls.append(kwargs["scandir"]) or [])
    # Stand-in for the live directory; the reconciler above is a stub either way.
    monkeypatch.setattr(sm, "S6_DYNAMIC_SCANDIR", tmp_path / "live-scandir")
    monkeypatch.delenv("S6_PROFILE_GATEWAY_SCANDIR", raising=False)
    monkeypatch.setenv("HERMES_HOME", str(container_root if served else tmp_path / "foreign"))

    assert container_boot.main() == 0
    assert calls == ([tmp_path / "live-scandir"] if served else [])
