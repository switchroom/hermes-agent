"""Background-process reader and PTY-start fixes the fork keeps over upstream.

* The PTY reader drains to EOF: a child reaped while its last output is still buffered in the
  PTY must not lose that output (``while isalive()`` stopped before reading it).
* A reader thread binds its producer's HERMES_HOME: a process that outlives a change of the
  process-wide ``HERMES_HOME`` still writes its result into the home that spawned it.
* A PTY start that failed after the child launched is not retried in pipe mode (the command
  could run twice); a start that never launched a child still falls back to pipe mode.
"""

import json
import os

import pytest

import terminal_backends.process_registry as module
from terminal_backends.process_registry import ProcessRegistry, ProcessSession
from tests.waiting import wait_until


@pytest.fixture
def unscoped(monkeypatch):
    monkeypatch.setattr(module, "_is_supervised_gateway_process", lambda: False)


class _ReapedPty:
    """A PTY whose child is already reaped while output is still buffered."""

    exitstatus = 0

    def __init__(self, chunks):
        self._chunks = list(chunks)

    def isalive(self):
        return False

    def read(self, _size):
        if self._chunks:
            return self._chunks.pop(0)
        raise EOFError

    def wait(self):
        return 0

    def write(self, _data):
        return 0


def test_pty_reader_drains_buffered_output_after_child_reaped():
    registry = ProcessRegistry()
    session = ProcessSession(id="proc_drain", command="printf done", task_id="t")
    session._pty = _ReapedPty([b"final line one\n", b"final line two\n"])
    registry._running[session.id] = session

    registry._pty_reader_loop(session)

    assert session.exited and session.exit_code == 0
    assert "final line one" in session.output_buffer
    assert "final line two" in session.output_buffer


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
