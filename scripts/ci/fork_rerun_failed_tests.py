#!/usr/bin/env python3
"""Fork-only: re-run a failed Python test slice's failing files once, alone, after the slice.

``.github/workflows/fork-tests.yml`` runs each ``Run tests (k, 16)`` slice through Nous's
``scripts/run_tests.sh`` with the runner's own in-load retry off
(``HERMES_TEST_FILE_RETRIES=0``), tees its output, and calls this script only when the
slice failed. It reads the runner's closing failure report and re-runs each failing file
exactly once, one at a time, on the now quiet runner. A timing race that four busy workers
provoke (20 Dec: ``tests/tools/test_connector_approval_effect.py`` asserted a thread count
while the finished thread was still exiting, failed both in-load attempts, and ejected
PR #460 from the merge queue) passes there; a real failure fails again.

The slice passes only when **every** failing file

* failed with test failures or pytest ERRORs on named tests (not a collection or import
  error, a crash, a file timeout, or "no tests ran", which are never re-run),
* is one of at most ``MAX_RERUN_FILES`` failing files in the slice, and
* passes its re-run, where each originally failing test is present in the re-run's JUnit
  report and passed (not skipped, not missing).

Anything the report does not account for exactly (a count that does not add up, a cause
header this script does not know, an empty report) re-runs nothing and keeps the slice
red. Every outcome is recorded: a ``::warning`` annotation per flake, a table in the job
summary, and a JSON report (``--report``) the workflow uploads as an artifact. The
re-run's durations are discarded so the slice's duration cache stays first-run only.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Callable, Sequence

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import run_tests_parallel as runner

MAX_RERUN_FILES = 5
RERUN_TIMEOUT_SECONDS = 900
RERUN_CAUSES = frozenset({"failed", "errors"})
REPORT_SCHEMA = 1
DURATIONS_FILE = "test_durations.json"

_SUMMARY_RE = re.compile(r"^=== Summary: .*$", re.MULTILINE)
_SUMMARY_FAILED_RE = re.compile(r"; FAILED: (\d+) of \d+ files?\b")
_BUCKET_RE = re.compile(r"^=== (\d+) files? (.+) ===$")
_FILE_BLOCK_RE = re.compile(r"^--- (\S+\.py) ---$")
_NODE_RE = re.compile(r"^(?:FAILED|ERROR) (\S+\.py::.+?)(?: - .*)?$")
# Markers the runner writes into a failing file's output for causes never re-run.
_RUNAWAY_MARKERS = ("s exceeded; process tree SIGKILL'd", "(interpreter crashed:", "with no output:")

Run = Callable[[list[str]], int]


@dataclass
class Failure:
    file: str
    cause: str
    tests: list[str] = field(default_factory=list)
    rerun: str = "not_rerun"  # passed | failed | not_rerun
    reason: str = ""


@dataclass
class Parsed:
    failures: list[Failure]
    problem: str | None = None


def _header_causes() -> dict[str, str]:
    return {header: cause for cause, (header, _detail) in runner._FAILURE_BUCKETS.items()}


def parse_report(log: str) -> Parsed:
    """The failing files the runner's closing report names, with their cause and tests."""
    summaries = list(_SUMMARY_RE.finditer(log))
    if not summaries:
        return Parsed([], "no '=== Summary:' line")
    counted = _SUMMARY_FAILED_RE.search(summaries[-1].group(0))
    expected = int(counted.group(1)) if counted else 0
    start = log.rfind("\n=== Failure output ===\n")
    if start < 0:
        return Parsed([], "no '=== Failure output ===' section")
    lines = log[start:].splitlines()
    causes = _header_causes()
    blocks: dict[str, list[str]] = {}
    current: list[str] | None = None
    failures: list[Failure] = []
    cause: str | None = None
    for line in lines:
        if bucket := _BUCKET_RE.match(line):
            current = None
            cause = causes.get(bucket.group(2))
            if cause is None:
                return Parsed([], f"unknown failure cause header {line!r}")
            continue
        if cause is None:
            if block := _FILE_BLOCK_RE.match(line):
                current = blocks.setdefault(block.group(1), [])
            elif current is not None:
                current.append(line)
            continue
        if line.startswith("  ") and line.strip():
            path = line.split()[0]
            failures.append(Failure(path, cause))
    if not failures:
        return Parsed([], "the failure report names no file")
    if len(failures) != expected or len({f.file for f in failures}) != len(failures):
        return Parsed(failures, f"the report names {len(failures)} files, the summary {expected}")
    for failure in failures:
        output = blocks.get(failure.file)
        if output is None:
            return Parsed(failures, f"no failure output for {failure.file}")
        text = "\n".join(output)
        failure.tests = sorted({m.group(1) for line in output if (m := _NODE_RE.match(line.strip()))})
        if failure.cause not in RERUN_CAUSES:
            failure.reason = f"not re-run: {failure.cause.replace('_', ' ')}"
        elif runner._COLLECTION_ERROR_RE.search(text) or any(marker in text for marker in _RUNAWAY_MARKERS):
            failure.reason = "not re-run: collection error, crash or timeout"
        elif not failure.tests:
            failure.reason = "not re-run: no failing test named"
    return Parsed(failures)


def _junit_results(path: Path) -> dict[tuple[str, str], str]:
    """(classname, name) -> passed | failed | skipped for every testcase in a JUnit report."""
    results: dict[tuple[str, str], str] = {}
    # The report is this job's own pytest output, written into a private temp dir.
    for case in ET.parse(path).getroot().iter("testcase"):  # noqa: S314 -- trusted local file, see above
        outcome = "passed"
        for child in case:
            if child.tag in ("failure", "error"):
                outcome = "failed"
            elif child.tag == "skipped" and outcome == "passed":
                outcome = "skipped"
        results[(case.get("classname", ""), case.get("name", ""))] = outcome
    return results


def _junit_key(node: str) -> tuple[str, str]:
    path, *rest = node.split("::")
    module = path.removesuffix(".py").replace("/", ".")
    return ".".join([module, *rest[:-1]]), rest[-1] if rest else ""


def rerun_verdict(failure: Failure, rc: int, junit: Path) -> str:
    """Why this re-run does not prove the file, or ``""`` when it does."""
    if rc != 0:
        return f"failed again (exit {rc})"
    try:
        results = _junit_results(junit)
    except (OSError, ET.ParseError) as exc:
        return f"re-run left no readable JUnit report ({exc})"
    if not results:
        return "re-run ran no test"
    for node in failure.tests:
        outcome = results.get(_junit_key(node))
        if outcome != "passed":
            return f"{node} {outcome or 'did not run'} on the re-run"
    return ""


def _default_run(command: list[str]) -> int:
    # The runner bounds the file itself (HERMES_TEST_FILE_TIMEOUT, 600 s in CI); this outer
    # bound only catches a runner that never returns. A timeout is a failure, never a pass.
    try:
        return subprocess.run(command, cwd=ROOT, check=False, timeout=RERUN_TIMEOUT_SECONDS).returncode
    except subprocess.TimeoutExpired:
        return 124


def rerun(failures: Sequence[Failure], workdir: Path, run: Run = _default_run) -> None:
    """Re-run each eligible file once, one at a time, recording the outcome on it."""
    durations = ROOT / DURATIONS_FILE
    saved = workdir / "durations.before.json"
    had_durations = durations.exists()
    if had_durations:
        shutil.copy2(durations, saved)
    try:
        for index, failure in enumerate(failures, 1):
            junit = workdir / f"rerun-{index}.xml"
            print(f"::group::Re-run {failure.file} once, alone", flush=True)
            rc = run(["bash", "scripts/run_tests.sh", "-j", "1", "--file-retries", "0",
                      failure.file, f"--junitxml={junit}"])
            print("::endgroup::", flush=True)
            problem = rerun_verdict(failure, rc, junit)
            failure.rerun = "failed" if problem else "passed"
            failure.reason = problem or "failed in the slice, passed when re-run alone"
    finally:
        if had_durations:
            shutil.copy2(saved, durations)
        else:
            durations.unlink(missing_ok=True)


def decide(parsed: Parsed) -> tuple[list[Failure], str | None]:
    """The files to re-run, or why nothing is re-run."""
    if parsed.problem:
        return [], f"the runner's failure report could not be read exactly ({parsed.problem})"
    blocked = [f for f in parsed.failures if f.reason]
    if blocked:
        return [], f"{len(blocked)} failing file(s) cannot be re-run"
    if len(parsed.failures) > MAX_RERUN_FILES:
        for failure in parsed.failures:
            failure.reason = f"not re-run: {len(parsed.failures)} files failed (cap {MAX_RERUN_FILES})"
        return [], f"{len(parsed.failures)} files failed, more than the {MAX_RERUN_FILES} a re-run may cover"
    return list(parsed.failures), None


def _escape(text: str) -> str:
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def annotate(failures: Sequence[Failure], label: str) -> list[str]:
    lines = []
    for failure in failures:
        tests = ", ".join(t.split("::", 1)[1] for t in failure.tests) or "(no test named)"
        if failure.rerun == "passed":
            lines.append(f"::warning file={failure.file},title=FLAKY test (passed on re-run)::"
                         + _escape(f"{label}: {failure.file} failed in the slice and passed when re-run "
                                   f"alone ({tests}). Fix the flake."))
        else:
            lines.append(f"::error file={failure.file},title=Test failed (no flake)::"
                         + _escape(f"{label}: {failure.file}: {failure.reason} ({tests})"))
    return lines


def summary_markdown(failures: Sequence[Failure], label: str, verdict: str, note: str | None) -> str:
    title = "Flaky tests (passed on re-run)" if verdict == "passed" else "Failed tests"
    out = [f"### {title}: {label}", ""]
    if note:
        out += [note, ""]
    out += ["| File | Cause | Failing tests | Re-run | Detail |", "|---|---|---|---|---|"]
    for f in failures:
        tests = "<br>".join(f"`{t.split('::', 1)[1]}`" for t in f.tests) or "-"
        out.append(f"| `{f.file}` | {f.cause} | {tests} | {f.rerun} | {f.reason} |")
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None, run: Run = _default_run) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--log", type=Path, required=True, help="the slice run's combined output")
    parser.add_argument("--exit-code", type=int, required=True, help="the slice run's exit status")
    parser.add_argument("--report", type=Path, required=True, help="JSON report to write")
    parser.add_argument("--label", default="Python tests", help="job label for annotations and the summary")
    args = parser.parse_args(argv)
    if args.exit_code == 0:
        return 0
    parsed = parse_report(args.log.read_text(encoding="utf-8-sig", errors="replace"))
    selected, note = decide(parsed)
    if selected:
        with tempfile.TemporaryDirectory(prefix="fork-rerun-") as work:
            rerun(selected, Path(work), run)
    failures = parsed.failures
    verdict = "passed" if selected and all(f.rerun == "passed" for f in failures) else "failed"
    report = {
        "schema_version": REPORT_SCHEMA,
        "label": args.label,
        "verdict": verdict,
        "note": note,
        "run_url": (f"{os.environ.get('GITHUB_SERVER_URL', '')}/{os.environ.get('GITHUB_REPOSITORY', '')}"
                    f"/actions/runs/{os.environ.get('GITHUB_RUN_ID', '')}") if os.environ.get("GITHUB_RUN_ID") else "",
        "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT", ""),
        "event": os.environ.get("GITHUB_EVENT_NAME", ""),
        "sha": os.environ.get("GITHUB_SHA", ""),
        "files": [asdict(f) for f in failures],
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    for line in annotate(failures, args.label):
        print(line, flush=True)
    if note:
        print(f"re-run: {note}; the slice stays failed", flush=True)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as out:
            out.write(summary_markdown(failures, args.label, verdict, note))
    if verdict == "passed":
        print(f"re-run: {len(failures)} flaky file(s) passed alone; the slice passes, flakes recorded", flush=True)
        return 0
    return args.exit_code or 1


if __name__ == "__main__":
    sys.exit(main())
