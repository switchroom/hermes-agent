#!/usr/bin/env python3
"""Re-run a failed test slice's failing files once, one at a time, on the now quiet runner.

    fork_rerun_failed_tests.py <the slice's log>

A timing race that four busy workers provoke passes alone; a real failure fails again (20 Dec:
one such race ejected a good pull request from the merge queue). Only files whose tests failed
are re-run, at most ``MAX_FILES``. A crash, a timeout, a collection error, or a report whose
failure count does not add up stays red.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts import run_tests_parallel as runner

MAX_FILES = 5
RERUN = {"failed", "errors"}  # the runner's names for "a named test failed"
# The runner's notes on a file that named a failure and then crashed or was killed.
RUNAWAY = ("s exceeded; process tree SIGKILL'd", "(interpreter crashed:", "with no output:")
_COUNT = re.compile(r"^=== Summary: .*; FAILED: (\d+) of \d+ files?\b", re.MULTILINE)
_BUCKET = re.compile(r"^=== \d+ files? (.+) ===$")


def files_to_rerun(log: str) -> list[str]:
    """The failing files, or none when any of them may not be re-run."""
    causes = {header: cause for cause, (header, _) in runner._FAILURE_BUCKETS.items()}
    counts, report = _COUNT.findall(log), log[max(log.rfind("\n=== Failure output ==="), 0):]
    found: list[tuple[str, str | None]] = []
    cause, in_bucket = None, False
    for line in report.splitlines():
        if bucket := _BUCKET.match(line):
            cause, in_bucket = causes.get(bucket.group(1)), True
        elif in_bucket and line.startswith("  ") and line.strip():
            found.append((line.split()[0], cause))
    if not counts or len(found) != int(counts[-1]) or not 0 < len(found) <= MAX_FILES:
        return []
    if any(cause not in RERUN for _, cause in found) or any(mark in report for mark in RUNAWAY):
        return []
    if runner._COLLECTION_ERROR_RE.search(report):
        return []
    return [path for path, _ in found]


def main(log: Path) -> int:
    files = files_to_rerun(log.read_text(encoding="utf-8-sig", errors="replace"))
    if not files:
        print("::error::Not a possible flake: nothing is re-run.")
        return 1
    failed = 0
    for path in files:
        code = subprocess.run(["bash", "scripts/run_tests.sh", "-j", "1", "--file-retries", "0", path],
                              cwd=ROOT, check=False, timeout=900).returncode
        failed |= code != 0
        print(f"::error file={path}::Failed again when run alone." if code else
              f"::warning file={path},title=Flaky test::Failed in the slice, passed alone. Fix the flake.", flush=True)
    return int(failed)


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
