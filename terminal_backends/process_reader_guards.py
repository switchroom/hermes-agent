"""Switchroom safeguards for long-running background readers."""

from contextvars import copy_context
import sys
import threading

from hermes_constants import get_hermes_home, set_hermes_home_override
from terminal_backends.fd_wait import open_fd_waiter
from terminal_backends.hosted_scope import hosted_scope


def make_reader_thread(target, name, *args) -> threading.Thread:
    """Pin a local producer's home even if HERMES_HOME changes before exit."""
    context = copy_context()
    if hosted_scope() is None:
        context.run(set_hermes_home_override, get_hermes_home().absolute())
    return threading.Thread(target=context.run, args=(target, *args), daemon=True, name=name)


def pty_chunks(pty, size: int = 4096, drain_max: int | None = None):
    """Yield what a PTY reader ingests: chunks while the child lives, then what it left buffered.

    Offered to Nous as branch ``nous/pty-reader-drain-after-exit`` (terminal_backends.fd_wait); drop
    this copy when Nous has it. ``while pty.isalive(): read()`` alone stopped at the child's exit, so
    output still in the PTY buffer was dropped. After the exit only bytes that are already readable
    are taken (a zero-timeout wait), so a descendant that ignores SIGHUP and keeps the slave open
    cannot park the reader; ``drain_max`` (bytes or characters taken after the exit) ends a drain
    that a descendant which keeps writing would otherwise keep going forever.
    """
    while pty.isalive():
        try:
            chunk = pty.read(size)
        except (EOFError, OSError, ValueError):  # the child's side closed, or the handle did
            return
        if chunk:
            yield chunk
    fd = getattr(pty, "fd", None)
    if sys.platform == "win32" or not isinstance(fd, int):  # Windows keeps stock Nous behaviour: no post-exit drain
        return
    try:
        waiter = open_fd_waiter(fd)
    except OSError:
        return
    if waiter is None:
        return
    drained = 0
    try:
        while (drain_max is None or drained < drain_max) and waiter.wait(0):
            try:
                chunk = pty.read(size)
            except (EOFError, OSError, ValueError):  # the slave side is closed and nothing is left
                return
            if not chunk:
                return
            drained += len(chunk)
            yield chunk
    finally:
        waiter.close()


def guard_pipe_retry(session, reap, error):
    """An error after launch must not execute the command again in pipe mode."""
    if session.pid is not None:
        reap(session, session._pty)
        raise RuntimeError("PTY startup uncertain; original command was not retried") from error
