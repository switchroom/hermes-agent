#!/usr/bin/env python3
"""Fork-only: a merge-queue run skips the Python test lane its exact tree already passed.

The queue builds one commit per entry (main plus the queued PRs) and runs the full
``Fork CI`` on it. When main has not moved since the PR's own run, that commit has the
same tree the PR run already tested: sixteen shards, about fifteen minutes each, run
twice on identical bytes. The same happens when an entry is re-queued onto a tree an
earlier queue run already tested.

This step emits ``tests_reused=true`` only when a run of ``.github/workflows/fork-ci.yml``
in this repository proves the Python test lane for the queue commit's tree:

* the run is a ``merge_group`` run, or a ``pull_request`` run of a same-repository
  branch, completed ``success`` in its newest attempt, started at most three days ago;
* the commit it tested (the single commit GitHub loaded its reusable workflows from:
  the queue commit, or the PR's ``refs/pull/N/merge`` commit) has exactly this tree;
* in that attempt both aggregate jobs succeeded, every job is ``success`` or
  ``skipped``, and every Python test shard ``(1..N, N)`` succeeded;
* for a ``pull_request`` proof, the queue entry changes no workflow or action
  (``.github/``): such an entry always gets its tests run as a queue event, because
  that is where a step can be made to depend on the event.

The test lane takes no event or diff input (fork-tests.yml), so an identical tree is an
identical run. Every other lane (lint, JS, catalog, remote backends, guards, ancestry)
still runs in the queue as before. Anything else (no proof, an API error, a malformed
answer) fails closed: ``tests_reused=false``.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from typing import Any, Callable, Mapping

WORKFLOW_FILE = "fork-ci.yml"
WORKFLOW_PATH = ".github/workflows/fork-ci.yml"
QUEUE_BRANCH_PREFIX = "gh-readonly-queue/main/"
AGGREGATE_JOBS = ("All required checks pass", "Image required checks pass")
TEST_SHARD_RE = re.compile(r"^Python tests / Run tests \((\d+), (\d+)\)$")
# A queue entry that changes a workflow or action is always tested as a queue event.
CI_DEFINITION_PREFIXES = (".github/",)
MAX_PROOF_AGE = timedelta(days=3)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
PR_MERGE_REF_RE = re.compile(r"^refs/pull/\d+/merge$")
_MAX_PAGES = 10
_MAX_CANDIDATES = 3
# The compare API lists at most this many files; a longer diff is treated as unknown.
_COMPARE_FILE_CAP = 300
LOOKUP_ERRORS = (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError)

Api = Callable[[str], Any]
Log = Callable[[str], None]


def gh_api(path: str) -> Any:
    result = subprocess.run(
        ["gh", "api", path], capture_output=True, text=True, check=False, timeout=60
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"gh api {path} failed")
    return json.loads(result.stdout)


def list_runs(api: Api, repo: str, query: str) -> list[dict[str, Any]]:
    payload = api(f"repos/{repo}/actions/workflows/{WORKFLOW_FILE}/runs?{query}")
    runs = payload.get("workflow_runs") if isinstance(payload, Mapping) else None
    if not isinstance(runs, list) or not all(isinstance(run, dict) for run in runs):
        raise ValueError("workflow runs response is malformed")
    return runs


def list_jobs(api: Api, repo: str, run_id: int, attempt: int) -> list[dict[str, Any]]:
    jobs: list[dict[str, Any]] = []
    for page in range(1, _MAX_PAGES + 1):
        payload = api(
            f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100&page={page}"
        )
        batch = payload.get("jobs") if isinstance(payload, Mapping) else None
        if not isinstance(batch, list) or not all(isinstance(job, dict) for job in batch):
            raise ValueError("jobs response is malformed")
        jobs.extend(batch)
        if len(batch) < 100:
            return jobs
    raise ValueError("too many jobs to read every one")


def jobs_problem(run_id: int, attempt: int, sha: str, jobs: list[dict[str, Any]]) -> str | None:
    """Why these job records do not show a fully green attempt of this run, or None."""
    for job in jobs:
        if job.get("run_id") != run_id or job.get("run_attempt") != attempt or job.get("head_sha") != sha:
            return f"job {job.get('name')!r} does not belong to run {run_id} attempt {attempt}"
    bad = [
        f"{job.get('name')}={job.get('conclusion')}"
        for job in jobs
        if job.get("status") != "completed" or job.get("conclusion") not in ("success", "skipped")
    ]
    if bad:
        return f"jobs that did not pass: {', '.join(sorted(bad))}"
    for name in AGGREGATE_JOBS:
        matching = [job for job in jobs if job.get("name") == name]
        if len(matching) != 1 or matching[0].get("conclusion") != "success":
            return f"no single successful {name!r} job"
    return None


def tests_ran_green(jobs: list[dict[str, Any]]) -> bool:
    """True when every Python test shard ``(1..N, N)`` of one matrix succeeded."""
    passed: set[int] = set()
    totals: set[int] = set()
    for job in jobs:
        match = TEST_SHARD_RE.match(str(job.get("name", "")))
        if not match:
            continue
        if job.get("conclusion") != "success":
            return False
        passed.add(int(match.group(1)))
        totals.add(int(match.group(2)))
    if len(totals) != 1:
        return False
    return passed == set(range(1, totals.pop() + 1))


def _commit(api: Api, repo: str, sha: str) -> tuple[str, list[str]]:
    payload = api(f"repos/{repo}/git/commits/{sha}")
    tree = payload["tree"]["sha"]
    parents = [parent["sha"] for parent in payload["parents"]]
    if payload.get("sha") != sha or not SHA_RE.match(str(tree)) or not all(SHA_RE.match(str(p)) for p in parents):
        raise ValueError(f"commit response for {sha} is malformed")
    return tree, parents


def _tested_commit(run: Mapping[str, Any], repo: str) -> str | None:
    """The one commit GitHub loaded this run's own reusable workflows from, or None.

    Every lane is a local reusable workflow, so this is the commit the run executed:
    the queue commit for ``merge_group``, the ``refs/pull/N/merge`` commit for
    ``pull_request``. It is recorded by GitHub, not reported by the run's own code.
    """
    local = [
        entry
        for entry in run.get("referenced_workflows") or []
        if isinstance(entry, Mapping) and str(entry.get("path", "")).startswith(f"{repo}/.github/workflows/")
    ]
    shas = {entry.get("sha") for entry in local}
    refs = {entry.get("ref") for entry in local}
    if len(shas) != 1 or len(refs) != 1:
        return None
    sha, ref = str(shas.pop()), str(refs.pop())
    if not SHA_RE.match(sha):
        return None
    if run.get("event") == "merge_group":
        return sha if sha == run.get("head_sha") and ref.startswith(f"refs/heads/{QUEUE_BRANCH_PREFIX}") else None
    if run.get("event") == "pull_request":
        return sha if PR_MERGE_REF_RE.match(ref) else None
    return None


def _run_problem(run: Mapping[str, Any], repo: str, event: str, now: datetime) -> str | None:
    if run.get("event") != event or run.get("path") != WORKFLOW_PATH:
        return "not this workflow and event"
    if (run.get("repository") or {}).get("full_name") != repo or (run.get("head_repository") or {}).get("full_name") != repo:
        return "not a run of a branch in this repository"
    if event == "merge_group" and not str(run.get("head_branch", "")).startswith(QUEUE_BRANCH_PREFIX):
        return "not a merge-queue branch"
    if run.get("status") != "completed" or run.get("conclusion") != "success":
        return f"{run.get('status')}/{run.get('conclusion')}"
    started = datetime.fromisoformat(str(run["created_at"]))
    if not timedelta(0) <= now - started <= MAX_PROOF_AGE:
        return f"started {run['created_at']}, outside the {MAX_PROOF_AGE.days}-day window"
    return None


def _proves_tests(api: Api, repo: str, run_id: Any, event: str, tree: str, now: datetime, log: Log) -> str | None:
    """Return the run URL when this run proves the Python test lane for ``tree``."""
    if not isinstance(run_id, int):
        return None
    run = api(f"repos/{repo}/actions/runs/{run_id}")
    url = str(run.get("html_url", ""))
    attempt = run.get("run_attempt")
    if run.get("id") != run_id or not isinstance(attempt, int) or attempt < 1:
        log(f"queue reuse: run {run_id} has no valid id or attempt")
        return None
    if problem := _run_problem(run, repo, event, now):
        log(f"queue reuse: {url} is no proof ({problem})")
        return None
    tested = _tested_commit(run, repo)
    if tested is None:
        log(f"queue reuse: {url} does not name one tested commit")
        return None
    tested_tree, _parents = _commit(api, repo, tested)
    if tested_tree != tree:
        log(f"queue reuse: {url} tested tree {tested_tree}, not {tree}")
        return None
    jobs = list_jobs(api, repo, run_id, attempt)
    if problem := jobs_problem(run_id, attempt, str(run.get("head_sha")), jobs):
        log(f"queue reuse: {url} is no proof ({problem})")
        return None
    if not tests_ran_green(jobs):
        log(f"queue reuse: {url} did not run every Python test shard green")
        return None
    return url


def _changes_ci_definition(api: Api, repo: str, base: str, head: str) -> bool:
    """True when the entry touches a workflow or action, or the diff cannot be read in full."""
    payload = api(f"repos/{repo}/compare/{base}...{head}")
    files = payload.get("files") if isinstance(payload, Mapping) else None
    if not isinstance(files, list) or len(files) >= _COMPARE_FILE_CAP:
        return True
    for entry in files:
        if not isinstance(entry, Mapping) or not isinstance(entry.get("filename"), str):
            return True
        if any(str(entry.get(key, "")).startswith(CI_DEFINITION_PREFIXES) for key in ("filename", "previous_filename")):
            return True
    return False


def _newest(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    ordered = sorted(runs, key=lambda r: (str(r.get("created_at", "")), str(r.get("id", ""))), reverse=True)
    return ordered[:_MAX_CANDIDATES]


def find_tests_proof(
    repo: str,
    sha: str,
    api: Api = gh_api,
    *,
    exclude_run_id: int | None = None,
    now: datetime | None = None,
    log: Log = print,
) -> str | None:
    """Return the URL of a run proving the Python test lane for ``sha``'s tree, or None.

    Never raises: any doubt means the lane runs.
    """
    try:
        if not SHA_RE.match(sha):
            log(f"queue reuse: {sha!r} is not a full commit SHA")
            return None
        now = now or datetime.now(UTC)
        tree, parents = _commit(api, repo, sha)
        if len(parents) != 2:
            log(f"queue reuse: {sha} is not a merge of one PR head, so no PR run is considered")
        elif _changes_ci_definition(api, repo, parents[0], sha):
            log("queue reuse: this entry changes .github/ (or its diff is unreadable), so no PR run is considered")
        else:
            pr_runs = list_runs(api, repo, f"event=pull_request&head_sha={parents[1]}&status=success&per_page=20")
            for run in _newest([r for r in pr_runs if r.get("head_sha") == parents[1]]):
                if url := _proves_tests(api, repo, run.get("id"), "pull_request", tree, now, log):
                    log(f"queue reuse: tree {tree} already passed the Python tests in PR run {url}")
                    return url
        queue_runs = list_runs(api, repo, "event=merge_group&status=success&per_page=50")
        same_tree = [
            r for r in queue_runs
            if (r.get("head_commit") or {}).get("tree_id") == tree and r.get("id") != exclude_run_id
        ]
        for run in _newest(same_tree):
            if url := _proves_tests(api, repo, run.get("id"), "merge_group", tree, now, log):
                log(f"queue reuse: tree {tree} already passed the Python tests in queue run {url}")
                return url
        log(f"queue reuse: no earlier run proves the Python tests for tree {tree}")
        return None
    except LOOKUP_ERRORS as exc:
        log(f"queue reuse: lookup failed ({type(exc).__name__}: {exc}); running the Python tests")
        return None


def main(environ: Mapping[str, str] | None = None, api: Api = gh_api) -> int:
    env = os.environ if environ is None else environ
    own = env.get("RUN_ID", "")
    proof = find_tests_proof(
        env.get("REPO", ""), env.get("SHA", ""), api, exclude_run_id=int(own) if own.isdigit() else None
    )
    lines = [f"tests_reused={'true' if proof else 'false'}"]
    if proof:
        lines.append(f"tests_proof_url={proof}")
    if path := env.get("GITHUB_OUTPUT"):
        with open(path, "a", encoding="utf-8") as output:
            output.write("\n".join(lines) + "\n")
    if proof and (summary := env.get("GITHUB_STEP_SUMMARY")):
        with open(summary, "a", encoding="utf-8") as output:
            output.write(f"Python tests not repeated: this exact tree already passed them in {proof}\n")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
