"""Fork-only: a failed test slice re-runs its failing files once, alone, and stays a gate."""

from __future__ import annotations

import contextlib
import io
import json
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts import run_tests_parallel as runner
from scripts.ci import fork_rerun_failed_tests as rerun

FLAKY = "tests/tools/test_connector_approval_effect.py"
RACE = f"{FLAKY}::test_parallel_once_only_calls_each_get_their_own_decision"
OTHER = "tests/agent/test_other.py"


def _pytest_output(nodes: list[str], *, collect_error: bool = False, timeout: bool = False) -> str:
    if collect_error:
        return ("collected 0 items / 1 error\n___ ERROR collecting tests/x.py ___\nE   ImportError: boom\n"
                "ERROR tests/x.py\n1 error during collection\n")
    lines = ["collected 3 items", ""]
    if timeout:
        lines.insert(0, "(600s exceeded; process tree SIGKILL'd)")
    lines += [f"FAILED {node} - assert 2 == 1" for node in nodes]
    lines.append(f"=== {len(nodes)} failed, 2 passed in 1.0s ===")
    return "\n".join(lines) + "\n"


def _summary(failed: int, collect_error: bool = False) -> dict[str, int]:
    summary = {"passed": 2, "failed": failed}
    if collect_error:
        summary = {"collect_error": 1}
    return summary


def _log(failures: list[tuple[str, str, dict[str, int]]], total: int = 600, *, summary_count: int | None = None) -> str:
    """A slice log as Nous's runner prints it, using the runner's own report printers."""
    entries = [(ROOT / file, output, summary) for file, output, summary in failures]
    notes = runner._summary_notes(entries, total, 0, 0, 3)
    if summary_count is not None:
        notes = notes.replace(f"FAILED: {len(entries)} of", f"FAILED: {summary_count} of")
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        print("[ 50% | ...] ✓ tests/a.py (3✓, 1.0s)")
        print(f"=== Summary: {total} files, 6000 tests passed, {len(entries)} failed{notes} (100% complete) in 900.0s (4 workers) ===")
        print("=== Per-file subprocess time distribution ===")
        runner._print_failure_report(entries, ROOT)
    return buffer.getvalue()


def _race_log() -> str:
    return _log([(FLAKY, _pytest_output([RACE]), _summary(1))])


class FakeRun:
    """Stands in for ``scripts/run_tests.sh``: writes a JUnit report and returns an exit code."""

    def __init__(self, outcomes: dict[str, tuple[int, dict[str, str]]]) -> None:
        self.outcomes = outcomes
        self.commands: list[list[str]] = []

    def __call__(self, command: list[str]) -> int:
        self.commands.append(command)
        file = command[-2]
        junit = Path(command[-1].split("=", 1)[1])
        rc, cases = self.outcomes[file]
        body = []
        for node, outcome in cases.items():
            classname, name = rerun._junit_key(node)
            inner = {"passed": "", "failed": "<failure message='x'/>", "skipped": "<skipped/>"}[outcome]
            body.append(f'<testcase classname="{classname}" name="{name}">{inner}</testcase>')
        junit.write_text(f"<testsuites><testsuite>{''.join(body)}</testsuite></testsuites>", encoding="utf-8")
        return rc


def _main(tmp_path: Path, log: str, run: FakeRun, monkeypatch: pytest.MonkeyPatch, rc: int = 1) -> tuple[int, dict[str, Any], str]:
    log_path = tmp_path / "test-run.log"
    log_path.write_text(log, encoding="utf-8")
    report = tmp_path / "report" / "r.json"
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(rerun, "ROOT", tmp_path)  # the re-run's duration bookkeeping stays in tmp
    code = rerun.main(["--log", str(log_path), "--exit-code", str(rc), "--report", str(report),
                       "--label", "Run tests (7, 16)"], run=run)
    data = json.loads(report.read_text(encoding="utf-8")) if report.exists() else {}
    return code, data, summary.read_text(encoding="utf-8") if summary.exists() else ""


# ───────────────────────── parsing the runner's report ─────────────────────────

def test_the_runners_own_report_is_read_back_exactly() -> None:
    parsed = rerun.parse_report(_race_log())
    assert parsed.problem is None
    assert [(f.file, f.cause, f.tests, f.reason) for f in parsed.failures] == [(FLAKY, "failed", [RACE], "")]


def test_every_cause_header_the_runner_prints_is_known() -> None:
    # A Nous change to the report's cause headers must surface here, not as a silent no-rerun.
    assert set(rerun._header_causes().values()) == set(runner._FAILURE_BUCKETS)


@pytest.mark.parametrize("output,summary,reason", [
    (_pytest_output([], collect_error=True), _summary(0, collect_error=True), "not re-run: collect"),
    (_pytest_output([RACE], timeout=True), _summary(1), "not re-run: collection error, crash or timeout"),
    ("(interpreter crashed: SIGSEGV)\n", {"crashed": 1}, "not re-run: crashed"),
    ("pytest child exited 3 (0x00000003) with no output: x\n", {}, "not re-run: none ran"),
])
def test_collection_errors_crashes_and_timeouts_are_never_re_run(output: str, summary: dict[str, int], reason: str) -> None:
    parsed = rerun.parse_report(_log([(FLAKY, output, summary)]))
    assert parsed.problem is None
    assert parsed.failures[0].reason == reason
    selected, note = rerun.decide(parsed)
    assert selected == [] and note


def test_a_report_that_does_not_add_up_re_runs_nothing() -> None:
    parsed = rerun.parse_report(_log([(FLAKY, _pytest_output([RACE]), _summary(1))], summary_count=2))
    assert parsed.problem
    assert rerun.decide(parsed)[0] == []


@pytest.mark.parametrize("log", ["", "=== Summary: 1 files, 0 tests passed, 0 failed ===\n",
                                 "=== Summary: 1 files; FAILED: 1 of 1 file ===\n=== Failure output ===\n"])
def test_a_log_without_a_complete_report_re_runs_nothing(log: str) -> None:
    parsed = rerun.parse_report(log)
    assert parsed.problem
    assert rerun.decide(parsed)[0] == []


# ───────────────────────── the gate ─────────────────────────

def test_a_flake_passes_on_its_one_re_run_and_is_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run = FakeRun({FLAKY: (0, {RACE: "passed"})})
    code, report, summary = _main(tmp_path, _race_log(), run, monkeypatch)
    assert code == 0
    assert len(run.commands) == 1
    command = run.commands[0]
    assert command[:6] == ["bash", "scripts/run_tests.sh", "-j", "1", "--file-retries", "0"]
    assert report["verdict"] == "passed"
    assert report["files"] == [{"file": FLAKY, "cause": "failed", "tests": [RACE], "rerun": "passed",
                                "reason": "failed in the slice, passed when re-run alone"}]
    assert "Flaky tests (passed on re-run)" in summary and FLAKY in summary


def test_a_flake_is_annotated_as_a_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    _main(tmp_path, _race_log(), FakeRun({FLAKY: (0, {RACE: "passed"})}), monkeypatch)
    out = capsys.readouterr().out
    assert f"::warning file={FLAKY},title=FLAKY test (passed on re-run)::" in out


def test_a_deterministic_failure_fails_its_re_run_and_keeps_the_slice_red(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    code, report, summary = _main(tmp_path, _race_log(), FakeRun({FLAKY: (1, {RACE: "failed"})}), monkeypatch)
    assert code == 1
    assert report["verdict"] == "failed"
    assert report["files"][0]["rerun"] == "failed"
    assert "Failed tests" in summary


@pytest.mark.parametrize("cases", [{RACE: "skipped"}, {f"{FLAKY}::test_something_else": "passed"}, {}])
def test_the_failing_test_itself_must_pass_on_the_re_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cases: dict[str, str]) -> None:
    # A green exit is not enough: the test that failed must have run and passed.
    code, report, _ = _main(tmp_path, _race_log(), FakeRun({FLAKY: (0, cases)}), monkeypatch)
    assert code == 1
    assert report["files"][0]["rerun"] == "failed"


def test_one_failed_re_run_keeps_the_slice_red_even_if_another_file_flaked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    other = f"{OTHER}::TestThing::test_value[a]"
    log = _log([(FLAKY, _pytest_output([RACE]), _summary(1)), (OTHER, _pytest_output([other]), _summary(1))])
    run = FakeRun({FLAKY: (0, {RACE: "passed"}), OTHER: (1, {other: "failed"})})
    code, report, _ = _main(tmp_path, log, run, monkeypatch)
    assert code == 1
    assert {f["file"]: f["rerun"] for f in report["files"]} == {FLAKY: "passed", OTHER: "failed"}


def test_a_class_test_maps_to_its_junit_record(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    node = f"{OTHER}::TestThing::test_value[a-b]"
    log = _log([(OTHER, _pytest_output([node]), _summary(1))])
    code, _report, _ = _main(tmp_path, log, FakeRun({OTHER: (0, {node: "passed"})}), monkeypatch)
    assert code == 0


def test_a_file_that_cannot_be_re_run_blocks_every_re_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log = _log([(FLAKY, _pytest_output([RACE]), _summary(1)),
                (OTHER, _pytest_output([], collect_error=True), _summary(0, collect_error=True))])
    run = FakeRun({})
    code, report, _ = _main(tmp_path, log, run, monkeypatch)
    assert code == 1 and run.commands == []
    assert report["verdict"] == "failed"


def test_more_failing_files_than_the_cap_are_not_re_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    files = [f"tests/agent/test_f{i}.py" for i in range(rerun.MAX_RERUN_FILES + 1)]
    log = _log([(f, _pytest_output([f"{f}::test_x"]), _summary(1)) for f in files])
    run = FakeRun({})
    code, report, _ = _main(tmp_path, log, run, monkeypatch)
    assert code == 1 and run.commands == []
    assert all("cap" in f["reason"] for f in report["files"])


def test_the_slice_exit_code_is_kept_when_it_stays_red(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    code, _report, _ = _main(tmp_path, "", FakeRun({}), monkeypatch, rc=2)
    assert code == 2


def test_a_green_slice_does_nothing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    code, report, summary = _main(tmp_path, "", FakeRun({}), monkeypatch, rc=0)
    assert (code, report, summary) == (0, {}, "")


def test_the_re_run_leaves_the_slice_duration_cache_as_the_slice_wrote_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cache = tmp_path / rerun.DURATIONS_FILE
    cache.write_text('{"tests/a.py": 1.0}', encoding="utf-8")

    class Writes(FakeRun):
        def __call__(self, command: list[str]) -> int:
            cache.write_text(json.dumps({"tests/a.py": 1.0, FLAKY: 0.1}), encoding="utf-8")
            return super().__call__(command)

    code, _report, _ = _main(tmp_path, _race_log(), Writes({FLAKY: (0, {RACE: "passed"})}), monkeypatch)
    assert code == 0
    assert cache.read_text(encoding="utf-8") == '{"tests/a.py": 1.0}'


# ───────────────────────── the workflow wiring ─────────────────────────

def _test_job() -> dict[str, Any]:
    return yaml.safe_load((ROOT / ".github/workflows/fork-tests.yml").read_text(encoding="utf-8"))["jobs"]["test"]


def test_the_slice_has_one_re_run_and_no_in_load_retry() -> None:
    step = next(s for s in _test_job()["steps"] if s.get("name") == "Run tests")
    assert step["env"]["HERMES_TEST_FILE_RETRIES"] == "0"
    assert "set -o pipefail" in step["run"]
    assert '| tee "$log" || rc=$?' in step["run"]
    assert 'scripts/ci/fork_rerun_failed_tests.py --log "$log" --exit-code "$rc"' in step["run"]
    assert "continue-on-error" not in step


def test_the_re_run_report_is_uploaded_whatever_the_outcome() -> None:
    steps = _test_job()["steps"]
    run = next(i for i, s in enumerate(steps) if s.get("name") == "Run tests")
    upload = next(i for i, s in enumerate(steps) if s.get("with", {}).get("name") == "test-rerun-report-${{ matrix.slice }}")
    assert run < upload
    assert steps[upload]["if"] == "always()"
