"""Lower the CPU priority of Kanban workers (``kanban.worker_nice``), split out of the dispatcher."""

from __future__ import annotations

import os

MAX_NICE = 19


def apply_worker_nice(pid: int, kanban_cfg: dict | None = None) -> int:
    """Renice a freshly spawned worker to ``kanban.worker_nice`` (1-19); return the value applied.

    0 (default), out-of-range values, non-POSIX hosts and a refused ``setpriority`` all leave the
    worker untouched. Done from the dispatcher after ``Popen`` rather than a ``preexec_fn``, which
    is unsafe in a threaded gateway. Children the worker starts inherit the niceness.
    """
    if not hasattr(os, "setpriority"):
        return 0
    if kanban_cfg is None:
        from hermes_cli.config import load_config_readonly

        kanban_cfg = (load_config_readonly() or {}).get("kanban") or {}
    try:
        nice = int(kanban_cfg.get("worker_nice") or 0)
    except (TypeError, ValueError):
        return 0
    if not 0 < nice <= MAX_NICE:
        return 0
    try:
        os.setpriority(os.PRIO_PROCESS, pid, nice)
    except OSError:
        return 0
    return nice
