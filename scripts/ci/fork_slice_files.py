#!/usr/bin/env python3
"""Fork-only: this slice's test files, balanced by the pinned per-file duration cache.

    python3 scripts/ci/fork_slice_files.py --slice 3/16 > files.txt
    scripts/run_tests.sh --files-from files.txt

Nous's runner (``scripts/run_tests_parallel.py``, byte-identical to Nous) partitions ``--slice``
by its committed slice weights, because every slice job computes the partition on its own and a
duration cache restored separately per job can differ. Fork CI pins one immutable cache key for
the whole run, so every slice reads the byte-identical ``test_durations.json``; with that
guarantee the timed partition is the same in every slice and tracks this fork's own suite.

This uses Nous's discovery and Nous's LPT (longest processing time first) on that cache, then
hands the slice to the runner as an explicit file list. Only safe when every slice job reads the
identical cache file.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from scripts import run_tests_parallel as runner


def slice_files(slice_index: int, slice_count: int, repo_root: Path = REPO) -> list[Path]:
    """The files of slice ``slice_index`` (1-indexed) of ``slice_count``, longest first."""
    if not 1 <= slice_index <= slice_count:
        raise ValueError(f"slice index must be 1..{slice_count}, got {slice_index}")
    roots = [repo_root / p for p in runner._DEFAULT_ROOTS]
    files = runner._discover_files(roots)
    durations = runner._load_durations(repo_root)
    return runner._compute_lpt_slices(sorted(files), slice_count, durations, repo_root)[slice_index - 1]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--slice", required=True, metavar="I/N")
    args = parser.parse_args(argv)
    try:
        index, count = (int(part) for part in args.slice.split("/"))
        files = slice_files(index, count)
    except ValueError as exc:
        print(f"error: --slice {args.slice!r}: {exc}", file=sys.stderr)
        return 2
    if not files:
        print(f"error: slice {args.slice} holds no test files", file=sys.stderr)
        return 1
    print("\n".join(file.relative_to(REPO).as_posix() for file in files))
    print(f"Slice {index}/{count}: {len(files)} files, partition by durations", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
