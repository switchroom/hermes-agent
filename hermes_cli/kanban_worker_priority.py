"""Lower the CPU priority of Kanban workers (``kanban.worker_nice``), split out of the dispatcher."""

from __future__ import annotations

import os

MAX_NICE = 19


def apply_worker_nice(pid: int, kanban_cfg: dict | None = None) -> int:
    """Renice a freshly spawned worker's process group to ``kanban.worker_nice`` (1-19); return the value applied.

    The dispatcher spawns workers with ``start_new_session=True``, so the group is the worker and
    everything it has started; the group form also covers every thread, which Linux nices per-thread.

    0 (default), out-of-range values, non-POSIX hosts and a refused ``setpriority`` all leave the
    worker untouched. Done from the dispatcher after ``Popen`` rather than a ``preexec_fn``, which
    is unsafe in a threaded gateway. Children the worker starts inherit the niceness.
    """
    if not hasattr(os, "setpriority"):
        return 0
    if kanban_cfg is None:
        from hermes_cli.config import load_config_readonly

        kanban_cfg = (load_config_readonly() or {}).get("kanban") or {}
    raw = kanban_cfg.get("worker_nice")
    if isinstance(raw, bool):
        return 0
    try:
        nice = int(raw or 0)
    except (TypeError, ValueError):
        return 0
    if not 0 < nice <= MAX_NICE:
        return 0
    try:
        os.setpriority(os.PRIO_PGRP, pid, nice)
    except OSError:
        return 0
    return nice
