"""Fork-only: the capped post-exit PTY drain (terminal_backends/process_reader_guards.pty_chunks).

The same function is offered to Nous as branch ``nous/pty-reader-drain-after-exit``; these are its unit
tests, kept apart from test_process_registry_reader_fixes.py so that file still imports on a Nous tree
for the retirement retest.
"""

import os
import time

import pytest

from terminal_backends.process_reader_guards import pty_chunks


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
    read_fd, write_fd = os.pipe()
    os.write(write_fd, b"x" * 32 * 1024)  # more than the cap, within one pipe buffer
    try:
        started = time.monotonic()
        drained = sum(len(chunk) for chunk in pty_chunks(_ExitedPty(read_fd), size=4096, drain_max=16 * 1024))
        assert 16 * 1024 <= drained < 16 * 1024 + 4096
        assert time.monotonic() - started < 2
    finally:
        os.close(read_fd)
        os.close(write_fd)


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
