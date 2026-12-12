"""Fork-only: a recycled pid behind a stale SingletonLock is no holder."""
from __future__ import annotations

import os

from browser import launcher


def test_a_lock_naming_a_recycled_pid_is_not_a_holder(tmp_path):
    """A live PID whose argv does not name the profile (a recycled PID behind a stale ``SingletonLock``) is no
    holder: the launch takes the stale lock over instead of waiting then refusing."""
    udd = tmp_path / "stale-profile"
    udd.mkdir()
    os.symlink(f"{os.uname().nodename}-{os.getpid()}", udd / "SingletonLock")  # alive, but not a Chromium on udd
    assert launcher._live_local_holder(str(udd)) is None
