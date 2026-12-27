"""Fork-only: the fork's own copies of Nous CI files (scripts/ci/fork_ci_copies.json).

The fork runs fork-only copies and leaves the Nous files byte-identical, so a Nous sync
never conflicts in CI files. Nous's own tests keep reading the Nous files; these rerun the same
invariants on the copies the fork actually runs.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml

from tests.ci import test_clean_worktree_check as clean_worktree
from tests.ci import test_combined_check_jobs as combined
from tests.ci import test_js_tests_vitest_history as vitest_history

ROOT = Path(__file__).resolve().parents[2]
COPIES = json.loads((ROOT / "scripts/ci/fork_ci_copies.json").read_text(encoding="utf-8"))["copies"]
WORKFLOW_COPIES = {u: c for u, c in COPIES.items() if u.startswith(".github/workflows/")}

# Suites the fork never runs, so its copy leaves them out.
DROPPED_JOBS = {".github/workflows/fork-tests.yml": {"e2e", "e2e-upgrade-plan", "e2e-upgrade"}}


def _wf(rel: str) -> dict:
    return yaml.safe_load((ROOT / rel).read_text(encoding="utf-8-sig"))


def test_every_pair_names_two_existing_files_and_a_fork_only_copy():
    assert COPIES
    for upstream, copy in COPIES.items():
        assert (ROOT / upstream).is_file(), upstream
        assert (ROOT / copy).is_file(), copy
        assert "fork-" in copy and "fork-" not in upstream
    assert len(set(COPIES.values())) == len(COPIES)


@pytest.mark.parametrize("upstream,copy", sorted(WORKFLOW_COPIES.items()))
def test_a_workflow_copy_is_call_only_and_keeps_the_job_ids(upstream, copy):
    # Check names are "<Fork CI job> / <called job>": the copy must keep the job ids the
    # fork policy, the budgets and the push-reuse proof read. Call-only: Fork CI is its one caller.
    theirs, ours = _wf(upstream), _wf(copy)
    assert set(ours[True]) == {"workflow_call"}
    assert set(ours["jobs"]) == set(theirs["jobs"]) - DROPPED_JOBS.get(copy, set())
    assert ours["name"] != theirs["name"], "two workflows with one name are indistinguishable in Actions"


def test_copies_are_not_in_the_disabled_list():
    disabled = (ROOT / "scripts/ci/fork_disabled_workflows.txt").read_text(encoding="utf-8-sig").split()
    for copy in WORKFLOW_COPIES.values():
        assert Path(copy).name not in disabled


def test_every_checkout_job_of_the_copies_ends_with_the_clean_worktree_step(monkeypatch):
    monkeypatch.setattr(clean_worktree, "WORKFLOWS",
                        ("fork-tests.yml", "tests-os.yml", "fork-lint.yml", "fork-js-tests.yml"))
    jobs = list(clean_worktree._checkout_jobs())
    assert len(jobs) >= 6, [label for label, *_ in jobs]  # tests 1, tests-os 3, lint 1, js 1
    assert not [label for label, _, steps in jobs
                if steps[-1].get("uses") != clean_worktree.USES or "if" in steps[-1]]


@pytest.mark.parametrize("filename,job", [("fork-repo-guards.yml", "guards"), ("fork-lint.yml", "lint")])
def test_every_combined_check_of_the_copies_runs_after_an_earlier_failure(filename, job):
    combined.test_every_check_runs_whatever_an_earlier_check_did(filename, job)


def test_the_js_copy_drops_vitest_history_before_any_check(monkeypatch, tmp_path):
    monkeypatch.setattr(vitest_history, "WORKFLOW", ROOT / ".github/workflows/fork-js-tests.yml")
    vitest_history.test_restored_trees_lose_their_vitest_history_before_any_check(tmp_path)
