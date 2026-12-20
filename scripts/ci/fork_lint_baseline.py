#!/usr/bin/env python3
"""Fork-only entry point for the ruff + ty lint gate (wraps ``scripts/ci/lint_baseline.py``).

    python scripts/ci/fork_lint_baseline.py <the same arguments as lint_baseline.py>

Nous's gate stays byte-identical to Nous. It has no trusted parent: a type error Nous already
carries on its own main reads as "new" here the moment its line arrives or moves back, and the
gate's remedy is a ``# ty: ignore`` on Nous's line. This wrapper drops the diagnostics named in
``scripts/code_health/fork_allow.py::TY_GRANDFATHERED`` from both reports before Nous's gate
compares them, and changes nothing else. Fork CI and ``scripts/fork_check --only ty`` run it for
the ``diff`` and ``ty-gate`` commands; ``key``, ``generate`` and ``ty-pin`` are unaffected.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from scripts.ci import lint_baseline as upstream
from scripts.code_health.fork_allow import drop_grandfathered_ty

_nous_write_and_run_diff = upstream._write_and_run_diff


def _write_and_run_diff(repo, out_dir, *, head_ty: str, base_ty: str, **reports):
    return _nous_write_and_run_diff(repo, out_dir, head_ty=drop_grandfathered_ty(head_ty),
                                    base_ty=drop_grandfathered_ty(base_ty), **reports)


def main(argv: list[str] | None = None) -> int:
    vars(upstream).update(_write_and_run_diff=_write_and_run_diff)
    return upstream.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
