"""Switchroom safeguards for long-running background readers."""

from contextlib import suppress
from contextvars import copy_context
import threading

from hermes_constants import get_hermes_home, set_hermes_home_override
from terminal_backends.hosted_scope import hosted_scope


def make_reader_thread(target, name, *args) -> threading.Thread:
    """Pin a local producer's home even if HERMES_HOME changes before exit."""
    context = copy_context()
    if hosted_scope() is None:
        context.run(set_hermes_home_override, get_hermes_home().absolute())
    return threading.Thread(target=context.run, args=(target, *args), daemon=True, name=name)


def pty_chunks(pty):
    """A reaped child can still have buffered output. Drain until EOF or a final empty read."""
    with suppress(EOFError):
        while True:
            chunk = pty.read(4096)
            if chunk:
                yield chunk
            elif not pty.isalive():
                return


def guard_pipe_retry(session, reap, error):
    """An error after launch must not execute the command again in pipe mode."""
    if session.pid is not None:
        reap(session, session._pty)
        raise RuntimeError("PTY startup uncertain; original command was not retried") from error
