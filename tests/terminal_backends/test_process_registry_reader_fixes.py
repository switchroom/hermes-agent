"""Background-process reader and PTY-start fixes the fork keeps over upstream.

* The PTY reader keeps what the child left buffered at its exit (``while isalive()`` stopped before
  reading it), but takes only what is already readable and at most ``_FINAL_DRAIN_MAX_CHARS``: a
  descendant that ignores SIGHUP and keeps the terminal open must not park the reader. The capped
  drain is the one offered to Nous (branch ``nous/pty-reader-drain-after-exit``).
* A reader thread binds its producer's HERMES_HOME: a process that outlives a change of the
  process-wide ``HERMES_HOME`` still writes its result into the home that spawned it.
* A PTY start that failed after the child launched is not retried in pipe mode (the command
  could run twice); a start that never launched a child still falls back to pipe mode.
"""

import json
import os
import sys
import time

import pytest

import terminal_backends.process_registry as module
from terminal_backends.process_reader_guards import pty_chunks
from terminal_backends.process_registry import ProcessRegistry, ProcessSession
from tests.waiting import wait_until


@pytest.fixture
def unscoped(monkeypatch):
    monkeypatch.setattr(module, "_is_supervised_gateway_process", lambda: False)


@pytest.mark.platforms("posix")
def test_reader_writes_result_into_producer_home(tmp_path, monkeypatch, unscoped):
    home_a, home_b = tmp_path / "home-a", tmp_path / "home-b"
    home_a.mkdir()
    home_b.mkdir()
    gate = tmp_path / "gate"
    os.mkfifo(gate)
    monkeypatch.setenv("HERMES_HOME", str(home_a))
    registry = ProcessRegistry()
    # The child blocks until the test opens the fifo, after it has switched HERMES_HOME.
    session = registry.spawn_local(f"cat {gate} >/dev/null; echo produced", cwd=str(tmp_path))
    monkeypatch.setenv("HERMES_HOME", str(home_b))
    with open(gate, "w", encoding="utf-8"):
        pass
    assert session._completion_event.wait(15)

    result = home_a / "logs" / "process-results" / f"{session.id}.json"
    wait_until(result.exists, timeout=10, what="result written to the producer's home")
    assert "produced" in json.loads(result.read_text(encoding="utf-8"))["output"]
    assert not (home_b / "logs" / "process-results" / f"{session.id}.json").exists()


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("error_type", [OSError, ImportError])
def test_pty_start_failure_after_launch_is_not_retried(tmp_path, monkeypatch, unscoped, error_type):
    pytest.importorskip("ptyprocess")
    marker = tmp_path / "ran"
    registry = ProcessRegistry()

    def fail_after_launch(_session, _pty):
        raise error_type("ownership setup failed")

    monkeypatch.setattr(registry, "_own_pty_job", fail_after_launch)
    with pytest.raises(RuntimeError, match="not retried"):
        registry.spawn_local(f"echo once >> {marker}", cwd=str(tmp_path), use_pty=True)
    assert not registry._running
    if marker.exists():
        assert marker.read_text(encoding="utf-8").count("once") <= 1


@pytest.mark.platforms("posix")
@pytest.mark.parametrize(("error_type", "reason"), [
    (OSError, "the PTY spawn failed"),
    (ImportError, "the PTY library"),
])
def test_pty_start_failure_before_launch_falls_back_to_pipe(tmp_path, monkeypatch, unscoped, error_type, reason):
    ptyprocess = pytest.importorskip("ptyprocess")
    marker = tmp_path / "ran"

    def no_child(*_args, **_kwargs):
        raise error_type("no pty available")

    monkeypatch.setattr(ptyprocess.PtyProcess, "spawn", no_child)
    registry = ProcessRegistry()
    session = registry.spawn_local(f"echo once >> {marker}", cwd=str(tmp_path), use_pty=True)
    assert session._completion_event.wait(15)
    assert session.pty_fallback.startswith(reason)
    assert session.exit_code == 0 and marker.read_text(encoding="utf-8").count("once") == 1


class _ExitedPty:
    """A PTY whose child is already reaped; ``fd`` is a pipe holding what the child left buffered."""

    def __init__(self, fd):
        self.fd = fd

    def isalive(self):
        return False

    def read(self, size):
        data = os.read(self.fd, size)
        if not data:
            raise EOFError
        return data


@pytest.mark.platforms("posix")
def test_buffered_output_after_exit_is_read():
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"final line one\nfinal line two\n")
    os.close(write_fd)
    try:
        assert b"".join(pty_chunks(_ExitedPty(read_fd), size=8)) == b"final line one\nfinal line two\n"
    finally:
        os.close(read_fd)


@pytest.mark.platforms("posix")
def test_drain_stops_at_its_cap_when_a_descendant_keeps_writing():
    # A detached descendant that keeps writing keeps the buffer readable: the cap ends the drain.
    zero = os.open("/dev/zero", os.O_RDONLY)
    try:
        started = time.monotonic()
        drained = sum(len(chunk) for chunk in pty_chunks(_ExitedPty(zero), size=4096, drain_max=64 * 1024))
        assert 64 * 1024 <= drained < 64 * 1024 + 4096
        assert time.monotonic() - started < 2
    finally:
        os.close(zero)


@pytest.mark.platforms("posix")
def test_drain_does_not_wait_on_a_slave_held_open():
    # A detached descendant keeps the slave open and writes nothing: the drain returns at once.
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"tail")
    try:
        started = time.monotonic()
        assert list(pty_chunks(_ExitedPty(read_fd))) == [b"tail"]
        assert time.monotonic() - started < 2
    finally:
        os.close(read_fd)
        os.close(write_fd)


@pytest.mark.platforms("posix")
def test_slow_consumer_keeps_the_last_output(tmp_path, monkeypatch, unscoped):
    pytest.importorskip("ptyprocess")
    monkeypatch.setattr("hermes_cli.process_identity._update_supervised_pgids", lambda verb, pgids: None)
    registry = ProcessRegistry()
    # Each chunk takes a while to hand on, so the child finishes writing and exits mid-stream.
    monkeypatch.setattr(registry, "_emit_output", lambda *_args, **_kwargs: time.sleep(0.05))  # health: allow HX013 -- a slow consumer is the condition under test
    script = tmp_path / "emit.py"
    script.write_text("import sys\nsys.stdout.write('L' * 20000)\nsys.stdout.write('END')\n", encoding="utf-8")
    session = registry.spawn_local(f"{sys.executable} {script}; printf DONE", cwd=str(tmp_path), use_pty=True)
    assert session._completion_event.wait(30)
    assert session.output_buffer.endswith("ENDDONE")
    assert session.output_buffer.count("L") == 20000


@pytest.mark.platforms("posix")
def test_a_descendant_that_ignores_hangup_does_not_park_the_reader(tmp_path, monkeypatch, unscoped):
    """The shell exits while a background loop that ignores SIGHUP keeps the terminal open. Draining
    to EOF never returned here (the loop holds the slave open); the reader must still complete."""
    pytest.importorskip("ptyprocess")
    monkeypatch.setattr("hermes_cli.process_identity._update_supervised_pgids", lambda verb, pgids: None)
    marker = tmp_path / "holder-stop"
    holder = f"(trap '' HUP; while [ ! -e {marker} ]; do echo held || exit; sleep 0.05; done) &"
    session = ProcessRegistry().spawn_local(f"{holder} printf DONE", cwd=str(tmp_path), use_pty=True)
    try:
        assert session._completion_event.wait(15), "the reader stayed parked on a terminal a descendant holds open"
        assert "DONE" in session.output_buffer
    finally:
        marker.touch()
