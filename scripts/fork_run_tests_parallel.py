#!/usr/bin/env python3
"""Fork-only entry point for ``scripts/run_tests_parallel.py``: adds ``--scratch-root PATH``.

    python scripts/fork_run_tests_parallel.py --scratch-root /short/disk/path tests/foo/test_x.py

Nous's runner stays byte-identical to Nous and keeps its per-run temp roots under ``/var/tmp``.
A restricted environment where ``/var/tmp`` is not writable cannot run it at all. This wrapper
selects another disk-backed temporary parent; the runner creates and sweeps only its
``hermes-pytest-<uid>`` subtree there, with a fresh ``r-*`` directory per attempt. Keep the path
short, non-hidden and outside ``HERMES_HOME`` (hidden directories affect search tests; long
paths can exceed Unix socket limits). Every other argument is Nous's.

``scripts/run_tests.sh`` starts Nous's runner and does not know this option; use this file
directly, and only where the default root is not writable.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts import run_tests_parallel as runner

_FLAG = "--scratch-root"


def scratch_root(base: str) -> str:
    """``base``/hermes-pytest-<uid>, created: the one subtree the runner owns under ``base``."""
    name = "hermes-pytest" + (f"-{os.getuid()}" if hasattr(os, "getuid") else "")
    root = os.path.join(os.path.abspath(base), name)
    os.makedirs(root, exist_ok=True)
    return root


def _take_scratch_root(argv: list[str]) -> tuple[str | None, list[str]]:
    """Remove ``--scratch-root PATH`` / ``--scratch-root=PATH`` from the runner's own arguments
    (everything before a literal ``--``, which starts pytest's)."""
    end = argv.index("--") if "--" in argv else len(argv)
    for i, token in enumerate(argv[:end]):
        if token == _FLAG and i + 1 < end:
            return argv[i + 1], argv[:i] + argv[i + 2:]
        if token.startswith(_FLAG + "="):
            return token.split("=", 1)[1], argv[:i] + argv[i + 1:]
    return None, argv


def main() -> int:
    base, rest = _take_scratch_root(sys.argv[1:])
    if base is not None:
        vars(runner).update(_runner_scratch_root=lambda: scratch_root(base))
    sys.argv = [sys.argv[0], *rest]
    return runner.main()


if __name__ == "__main__":
    raise SystemExit(main())
