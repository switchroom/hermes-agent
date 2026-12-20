"""Fork: a gateway ``--replace`` with the dashboard still attached must not retire the WAL.

The fork used to stop the supervised dashboard around every ``gateway run --replace`` and keep it
down until the new gateway was up (``gateway/session_db_writers.py``, September 2026). That hold
treated a symptom: a process that had lost its SQLite POSIX locks (a raw ``open()``/``close()`` of
``state.db`` or ``-shm``) let the exiting gateway's last close unlink ``-wal``/``-shm`` under it,
and the replacement gateway then refused to open with ``DeletedWalGenerationError``.

The cause is fixed in the store itself: a writer holds OFD copies of the two locks
(``persistence.sqlite._state.lockguard``), a reader's own SQLite locks are intact because nothing
in the store opens a lock-bearing descriptor any more, and the close path only ends a generation
through SQLite's exclusive, lock-aware check. So the dashboard stays up across a replace. These
tests pin that with real processes: the old gateway closes and exits while a dashboard-shaped
process is still attached, and the replacement gateway opens the same store.

Linux-only: the scenario needs ``/proc``-visible descriptors and POSIX lock semantics.
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from persistence.sqlite._holder import StoreHolder
from persistence.sqlite._state.dbfile import iter_deleted_sqlite_sidecar_holders
from persistence.sqlite.conversation._store.messages import append_message
from tests.persistence_sqlite.core._wal_generation import GatewayWriter, gateway_writer, pin_wal

pytestmark = pytest.mark.platforms("linux")

_REPO_ROOT = Path(__file__).resolve().parents[2]

# A process attached to the same state.db the way the dashboard side is. ``writer`` is the shape
# of a hosted chat (the dashboard's TUI gateway child keeps a writer handle for the session);
# ``reader`` is the shape of the dashboard's own web routes (``read_only=True`` attaches).
# Commands: ``stray`` (the September bug: a raw open/close of state.db and -shm inside the
# holder), ``use`` (write or read through the attached handle), ``quit``.
# Events: ``ready`` | ``skip`` | ``strayed`` | ``used`` {refused, rows}.
_ATTACHED_CHILD = textwrap.dedent(
    """
    import json, os, sys
    from pathlib import Path
    repo, hermes_home, db_path, mode = sys.argv[1:5]
    sys.path.insert(0, repo)
    os.environ["HERMES_HOME"] = hermes_home
    import sqlite_support
    if sqlite_support.is_sqlite_wal_reset_vulnerable():
        sqlite_support.is_sqlite_wal_reset_vulnerable = lambda version_info=None: False
    sqlite_support.resolve_journal_mode = lambda: "wal"
    from persistence.sqlite._holder import StoreHolder
    from persistence.sqlite._state.errors import DeletedWalGenerationError
    from persistence.sqlite.conversation._store.messages import append_message

    def emit(**e):
        sys.stdout.write(json.dumps(e) + "\\n"); sys.stdout.flush()

    db = StoreHolder(Path(db_path), read_only=(mode == "reader"))

    def rows():
        return db._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]

    rows()  # the attached handle has read: it now holds the generation's locks
    emit(event="ready")
    for line in sys.stdin:
        cmd = line.strip()
        if cmd == "stray":
            for suffix in ("", "-shm"):
                os.close(os.open(db_path + suffix, os.O_RDONLY))
            emit(event="strayed")
        elif cmd == "use":
            try:
                if mode == "writer":
                    append_message(db, "gw-0", role="user", content="from the attached client")
                emit(event="used", refused=False, rows=rows())
            except DeletedWalGenerationError:
                emit(event="used", refused=True, rows=-1)
        elif cmd == "quit":
            break
    db.close()
    """
)


def _attach(tmp_path: Path, db_path: Path, mode: str) -> GatewayWriter:
    stderr_path = tmp_path / f"attached-{mode}-stderr.log"
    stderr = stderr_path.open("w", encoding="utf-8")
    try:
        proc = subprocess.Popen(
            [sys.executable, "-c", _ATTACHED_CHILD, str(_REPO_ROOT), str(tmp_path / "home"), str(db_path), mode],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=stderr,
            text=True, encoding="utf-8", bufsize=1,
            env={**os.environ, "HERMES_STATE_DB_GUARD_BYPASS": "1"},
        )
    finally:
        stderr.close()  # the child holds its own copy
    return GatewayWriter(proc, db_path, stderr_path)


def _generation(db_path: Path) -> tuple[int, int]:
    return tuple(Path(str(db_path) + suffix).stat().st_ino for suffix in ("-wal", "-shm"))


@pytest.mark.parametrize(
    ("mode", "stray_close"),
    [("writer", False), ("writer", True), ("reader", False)],
    ids=["hosted-chat-writer", "hosted-chat-writer-after-stray-close", "web-route-reader"],
)
def test_gateway_replace_with_dashboard_attached_keeps_the_wal_generation(tmp_path, monkeypatch, mode, stray_close):
    pin_wal(monkeypatch)
    with gateway_writer(tmp_path) as old_gateway:
        old_gateway.next_event("ready")
        db_path = old_gateway.path
        attached = _attach(tmp_path, db_path, mode)
        try:
            attached.next_event("ready")
            if stray_close:
                attached.send("stray")
                attached.next_event("strayed")
            generation = _generation(db_path)

            # The replace: the old gateway closes its store and exits; nothing stops the dashboard.
            old_gateway.send("close")
            assert old_gateway.next_event("closed")["error"] is None
            old_gateway.send("quit")
            assert old_gateway.wait_exit() == 0

            assert _generation(db_path) == generation, "the exiting gateway retired the WAL under the dashboard"
            assert iter_deleted_sqlite_sidecar_holders(db_path) == []

            # The replacement gateway opens the store (this is where the September latch refused).
            new_gateway = StoreHolder(db_path)
            try:
                append_message(new_gateway, "gw-0", role="user", content="from the replacement gateway")
                expected = new_gateway._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0]

                # The attached side keeps working on the same generation and sees the new write.
                attached.send("use")
                used = attached.next_event("used")
                assert used["refused"] is False, attached.stderr_text()
                assert used["rows"] == expected + (1 if mode == "writer" else 0)
                assert iter_deleted_sqlite_sidecar_holders(db_path) == []
            finally:
                new_gateway.close()
            attached.send("quit")
            assert attached.wait_exit() == 0, attached.stderr_text()
        finally:
            attached._teardown()


# Stands in for the s6-supervised ``hermes dashboard`` of this home: counts the SIGTERMs it gets
# and reports the count for every stdin line.
_DASHBOARD_STANDIN = textwrap.dedent(
    """
    import signal, sys
    terms = []
    signal.signal(signal.SIGTERM, lambda *_: terms.append(1))
    print("ready", flush=True)
    for _ in sys.stdin:
        print(len(terms), flush=True)
    """
)


@pytest.fixture
def supervised_dashboard(tmp_path):
    """A running stand-in for this home's dashboard service, as ``(home, process)``."""
    home = tmp_path / "home"
    home.mkdir()
    entry = tmp_path / "bin" / "hermes"
    entry.parent.mkdir()
    entry.write_text(_DASHBOARD_STANDIN, encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, str(entry), "dashboard", "--no-open"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8", bufsize=1,
        env={**os.environ, "HERMES_HOME": str(home), "HERMES_S6_SUPERVISED_CHILD": "1"},
    )
    try:
        assert proc.stdout.readline().strip() == "ready"
        yield home, proc
    finally:
        proc.kill()
        proc.wait(timeout=10)
        proc.stdout.close()
        proc.stdin.close()


def _sigterms_received(proc: subprocess.Popen) -> int:
    proc.stdin.write("report\n")
    proc.stdin.flush()
    return int(proc.stdout.readline())


@pytest.mark.asyncio
async def test_gateway_replace_start_does_not_signal_the_dashboard(monkeypatch, supervised_dashboard):
    """``gateway run --replace`` replaces the gateway only: the dashboard of the same home is
    s6's to supervise and keeps serving Mobile, Desktop and the web UI through the restart."""
    from unittest.mock import AsyncMock

    from gateway import code_skew, run, run_bootstrap as bootstrap, status
    from gateway.config import GatewayConfig
    from hermes_cli import resource_limits

    home, dashboard = supervised_dashboard
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(bootstrap, "_start_gateway_resolve_terminal_cwd", lambda: None)
    monkeypatch.setattr(bootstrap, "_start_gateway_early_environment_probe", lambda: None)
    monkeypatch.setattr(resource_limits, "apply_nofile_soft_limit", lambda: None)
    monkeypatch.setattr(code_skew, "record_boot_fingerprint", lambda: None)
    monkeypatch.setattr(run, "_host_attach_or_none", AsyncMock(return_value=None))
    monkeypatch.setattr(status, "get_running_pid", lambda: None)
    # Stop the launch right after the instance claim, before any listener opens: a replace has
    # done everything it does to other processes by then.
    monkeypatch.setattr(bootstrap, "_start_gateway_reserve_profiles", lambda homes: False)

    assert await bootstrap.start_gateway(GatewayConfig(), replace=True) is False

    assert _sigterms_received(dashboard) == 0, "the gateway replace signalled the dashboard"
    assert dashboard.poll() is None
