"""The stage2 hook on a container started as the hermes user (non-root) versus as root.

A non-root start cannot drop privileges (``s6-setuidgid`` fails setting supplementary groups) and
cannot re-own another user's files. So there the hook runs its steps as the user it already is,
skips the ownership walk over ``installs``/``cache/uv`` (tens of seconds on a large volume), runs
the config migration, and runs the dependency refresh and default-plugin preflight only when
``HERMES_BOOT_DEPENDENCY_REFRESH=1`` / ``HERMES_BOOT_DEFAULT_PLUGINS=1`` ask for them. A root
start keeps every step, run through the drop.

The whole checked-in hook runs against fake privileged tools (``tests/tools/docker_root_script_harness``).
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from tests.tools.docker_root_script_harness import (
    calls,
    redirect_root_tools,
    write_fake_getent,
    write_recorders,
)

REPO = Path(__file__).resolve().parents[2]
HOOK = REPO / "docker" / "stage2-hook.sh"
FAKED = ("chown", "chmod", "chgrp", "usermod", "groupmod", "groupadd")
# The hermes UID/GID the fake ``id`` reports: the test runner's own, so every file the test makes is
# hermes-owned unless a test reports a different hermes UID (``HERMES_FAKE_ID``).
HERMES_UID = str(os.getuid())


def _write_fake_id(bindir: Path) -> None:
    """``id``: ``-u`` alone prints ``$FAKE_UID``; any query about the hermes user prints
    ``$HERMES_FAKE_ID`` (the runner's UID by default; GID queries get the runner's GID)."""
    fake = bindir / "id"
    fake.write_text(
        '#!/bin/sh\nif [ "$#" -eq 1 ] && [ "$1" = -u ]; then echo "${FAKE_UID:-0}"; '
        f'elif [ "$1" = -g ] || [ "$1" = -G ]; then echo "${{HERMES_FAKE_GID:-{os.getgid()}}}"; '
        f'else echo "${{HERMES_FAKE_ID:-{HERMES_UID}}}"; fi\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)


def _recording(path: Path, log: Path, name: str, tail: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n" f'printf \'%s\\0\' "$#" \'{name}\' "$@" >> "{log}"\n' + tail,
                    encoding="utf-8")
    path.chmod(0o755)


class _Boot:
    def __init__(self, tmp_path: Path) -> None:
        if shutil.which("sh") is None:
            pytest.skip("sh not available")
        self.tmp = tmp_path
        self.log = tmp_path / "calls.log"
        self.fake = write_recorders(tmp_path / "fake", self.log, dict.fromkeys(FAKED, ""))
        _write_fake_id(self.fake)
        _recording(self.fake / "find", self.log, "find", 'exec /usr/bin/find "$@"\n')
        # The real drop's job after the user switch: run the rest of its argv.
        _recording(self.fake / "s6-setuidgid", self.log, "s6-setuidgid", 'shift\nexec "$@"\n')
        self.home = tmp_path / "home"
        for sub in ("installs/default/locks", "cache/uv", "profiles", "cron"):
            (self.home / sub).mkdir(parents=True)
        (self.home / "config.yaml").write_text("model: {}\n", encoding="utf-8")
        write_fake_getent(self.fake, self.home)
        self.install = tmp_path / "install"
        # The venv python: records its argv, and answers the config-backend probe with "file".
        _recording(self.install / ".venv" / "bin" / "python", self.log, "python",
                   'case "$*" in *selected_config_backend_name*) echo file ;; esac\nexit 0\n')
        (tmp_path / "build-uid").write_text(f"{HERMES_UID}\n", encoding="utf-8")

    def run(self, uid: str, **env: str) -> subprocess.CompletedProcess[str]:
        text = redirect_root_tools(HOOK.read_text(encoding="utf-8"), self.fake)
        for old, new in {'INSTALL_DIR="/opt/hermes"': f'INSTALL_DIR="{self.install}"',
                         "cat /etc/hermes/build-uid": f"cat {self.tmp / 'build-uid'}"}.items():
            assert text.count(old) == 1, old
            text = text.replace(old, new)
        script = self.tmp / "stage2-hook.sh"
        script.write_text(text, encoding="utf-8")
        base = {"PATH": "/usr/bin:/bin", "HOME": str(self.home), "HERMES_HOME": str(self.home),
                "XDG_RUNTIME_DIR": str(self.tmp / "xdg"), "LANG": "C.UTF-8", "FAKE_UID": uid}
        proc = subprocess.run(["sh", str(script)], capture_output=True, text=True, timeout=60,
                              env={**base, **env}, stdin=subprocess.DEVNULL, cwd=self.tmp, check=False)
        assert proc.returncode == 0, proc.stderr
        assert "[stage2] Setup complete" in proc.stdout, proc.stdout
        return proc

    def python_runs(self, marker: str) -> int:
        return sum(1 for argv in calls(self.log, "python") if any(marker in a for a in argv))

    def walked(self, sub: str) -> bool:
        """Whether a ``find`` without a depth bound walked ``sub``."""
        return any(str(self.home / sub) in argv and "-maxdepth" not in argv
                   for argv in calls(self.log, "find"))


MIGRATE, REFRESH, PLUGINS = "docker_config_migrate.py", "refresh_dependencies", "hermes_cli.default_plugins"


@pytest.mark.platforms("linux")
def test_nonroot_start_migrates_once_without_the_drop_or_the_ownership_walk(tmp_path: Path) -> None:
    boot = _Boot(tmp_path)
    proc = boot.run(HERMES_UID)

    assert calls(boot.log, "s6-setuidgid") == []
    assert not boot.walked("installs") and not boot.walked("cache/uv")
    assert boot.python_runs(MIGRATE) == 1
    assert "could not determine the config backend" not in proc.stdout
    assert boot.python_runs(REFRESH) == 0 and boot.python_runs(PLUGINS) == 0
    assert "skipping the dependency refresh" in proc.stdout
    assert "skipping the default plugins preflight" in proc.stdout


@pytest.mark.platforms("linux")
def test_nonroot_start_runs_the_opted_in_steps_once(tmp_path: Path) -> None:
    boot = _Boot(tmp_path)
    boot.run(HERMES_UID, HERMES_BOOT_DEPENDENCY_REFRESH="1", HERMES_BOOT_DEFAULT_PLUGINS="1")

    assert calls(boot.log, "s6-setuidgid") == []
    assert boot.python_runs(REFRESH) == 1 and boot.python_runs(PLUGINS) == 1
    assert boot.python_runs(MIGRATE) == 1


@pytest.mark.platforms("linux")
def test_root_start_walks_the_trees_and_runs_every_step_through_the_drop(tmp_path: Path) -> None:
    boot = _Boot(tmp_path)
    proc = boot.run("0")

    assert boot.walked("installs") and boot.walked("cache/uv")
    for marker in (MIGRATE, REFRESH, PLUGINS):
        assert boot.python_runs(marker) == 1, marker
    dropped = [argv for argv in calls(boot.log, "s6-setuidgid") if str(boot.install) in " ".join(argv)]
    assert len(dropped) == len(calls(boot.log, "python")), "a python step ran without the drop"
    assert "Non-root start" not in proc.stdout


@pytest.mark.platforms("linux")
def test_nonroot_start_with_a_hermes_owned_volume_warns_about_nothing(tmp_path: Path) -> None:
    boot = _Boot(tmp_path)
    (boot.home / "installs" / "default" / "locks" / "install.lock").touch()
    assert "cannot re-own" not in boot.run(HERMES_UID).stdout


@pytest.mark.platforms("linux")
def test_nonroot_start_names_a_misowned_install_lock_without_walking(tmp_path: Path) -> None:
    """Files the runner owns stand in for root-owned ones: the hook is told hermes has another
    UID (and the start runs as that UID, the only non-root start the hook accepts)."""
    boot = _Boot(tmp_path)
    lock = boot.home / "installs" / "default" / "locks" / "install.lock"
    lock.touch()
    other = str(os.getuid() + 1)
    proc = boot.run(other, HERMES_FAKE_ID=other)

    warning = [line for line in proc.stdout.splitlines() if "cannot re-own" in line]
    assert len(warning) == 1 and str(lock.parent) in warning[0], proc.stdout
    assert f"{os.getuid()}:{os.getgid()}" in warning[0], warning
    assert not boot.walked("installs") and not boot.walked("cache/uv")
