"""Which failed test files the slice may re-run once on its own."""

from __future__ import annotations

import pytest

from scripts import run_tests_parallel as runner
from scripts.ci import fork_rerun_failed_tests as rerun


def log(cause="failed", files=("tests/a.py",), count=None, extra=""):
    header = runner._FAILURE_BUCKETS[cause][0]
    listed = "".join(f"  {name}  (1 failed)\n" for name in files)
    return (f"=== Summary: 9 passed; FAILED: {len(files) if count is None else count} of 9 files\n"
            f"\n=== Failure output ===\n{extra}\n=== {len(files)} files {header} ===\n{listed}")


def test_named_test_failures_are_rerun():
    assert rerun.files_to_rerun(log(files=("tests/a.py", "tests/b.py"))) == ["tests/a.py", "tests/b.py"]


@pytest.mark.parametrize("text", [
    "",
    log(count=2),  # a file the report does not name
    log(files=[f"tests/{n}.py" for n in range(rerun.MAX_FILES + 1)]),
    log(extra="____ ERROR collecting tests/a.py ____"),
    *(log(extra=mark) for mark in rerun.RUNAWAY),
    *(log(cause) for cause in runner._FAILURE_BUCKETS if cause not in rerun.RERUN),
])
def test_anything_else_stays_red(text):
    assert rerun.files_to_rerun(text) == []


@pytest.mark.parametrize("codes, expected", [([0, 0], 0), ([0, 1], 1), ([1, 0], 1)])
def test_every_rerun_must_pass(monkeypatch, tmp_path, codes, expected):
    path, feed = tmp_path / "log", iter(codes)
    path.write_text(log(files=("tests/a.py", "tests/b.py")), encoding="utf-8")
    monkeypatch.setattr(rerun.subprocess, "run", lambda *a, **k: type("R", (), {"returncode": next(feed)}))
    assert rerun.main(path) == expected
