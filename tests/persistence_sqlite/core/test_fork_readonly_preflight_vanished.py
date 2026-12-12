"""Fork-only assertions moved out of the upstream test module (FS-3c-4D)."""

import os
from pathlib import Path

import pytest

from persistence.sqlite._state.repair import preflight_db_writability
from tests.persistence_sqlite.core import test_readonly_preflight as _upstream

hermes_home = _upstream.hermes_home

pytestmark = [
    pytest.mark.platforms("posix"),
    pytest.mark.skipif(
        hasattr(os, "geteuid") and os.geteuid() == 0,
        reason="root bypasses file permission checks",
    ),
]


def test_vanished_file_is_not_reported_as_read_only(hermes_home, monkeypatch):
    db = hermes_home / "state.db"
    db.write_bytes(b"\0" * 64)
    real_access = os.access

    def access(path, mode, *args, **kwargs):
        if Path(path) == db:
            db.unlink()
            return False
        return real_access(path, mode, *args, **kwargs)

    monkeypatch.setattr(os, "access", access)
    preflight_db_writability(db)
