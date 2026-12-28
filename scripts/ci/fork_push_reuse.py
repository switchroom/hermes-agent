#!/usr/bin/env python3
"""Fork-only: reuse the merge queue's CI proof for the commit a push put on main.

A squash merge queue builds one commit (main plus the queued PR), runs the full
``Fork CI`` on it as a ``merge_group`` event, then fast-forwards main to that very
commit. The ``push`` event that follows therefore tests the same SHA, hence the same
tree, that already passed. Re-running the suite spends ~17 runner-minutes and holds the
image publish gate for as long.

This step looks the proof up and emits ``reused=true`` only when every condition holds
for the exact pushed SHA:

* a ``merge_group`` run of ``.github/workflows/fork-ci.yml`` in this repository, on a
  ``gh-readonly-queue/main/`` branch, whose head SHA is the pushed SHA;
* its newest attempt completed ``success``;
* in that attempt the two aggregate jobs (``All required checks pass`` and
  ``Image required checks pass``) succeeded and every lane job is ``success`` or
  ``skipped``, with the Python test, lint and JS lanes each present and green.

Anything else (no queue run, an admin push, a failed or partial run, an API error) fails
closed: ``reused=false`` and the push runs the full normal selection. Nothing here reads
a check run or a PR comment; the proof is the Actions run and its job records.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from typing import Any, Callable, Mapping

WORKFLOW_FILE = "fork-ci.yml"
WORKFLOW_PATH = ".github/workflows/fork-ci.yml"
QUEUE_BRANCH_PREFIX = "gh-readonly-queue/main/"
AGGREGATE_JOBS = ("All required checks pass", "Image required checks pass")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_MAX_PAGES = 10
LOOKUP_ERRORS = (OSError, RuntimeError, ValueError, TypeError, KeyError, AttributeError, subprocess.SubprocessError)

Api = Callable[[str], Any]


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


# Each lane must have run (not just been skipped) in the queue run: a queue run that
# selected nothing proves nothing about the pushed tree.
REQUIRED_LANE_PREFIXES = ("Python tests / Run tests", "Python lints", "JS & TS checks")


def find_proof(repo: str, sha: str, api: Api = gh_api, log: Callable[[str], None] = print) -> str | None:
    """Return the proving run's URL, or None. Never raises: any doubt is no reuse."""
    try:
        if not SHA_RE.match(sha):
            log(f"reuse: {sha!r} is not a full commit SHA")
            return None
        candidates = [
            run
            for run in list_runs(api, repo, f"event=merge_group&head_sha={sha}&per_page=100")
            if run.get("event") == "merge_group"
            and run.get("head_sha") == sha
            and run.get("path") == WORKFLOW_PATH
            and str(run.get("head_branch", "")).startswith(QUEUE_BRANCH_PREFIX)
            and (run.get("repository") or {}).get("full_name") == repo
            and (run.get("head_repository") or {}).get("full_name") == repo
        ]
        if not candidates:
            log(f"reuse: no merge-queue {WORKFLOW_FILE} run for {sha}")
            return None
        run = max(candidates, key=lambda r: (str(r.get("created_at", "")), int(r.get("id", 0))))
        url = str(run.get("html_url", ""))
        if run.get("status") != "completed" or run.get("conclusion") != "success":
            log(f"reuse: newest queue run {url} is {run.get('status')}/{run.get('conclusion')}")
            return None
        run_id, attempt = run.get("id"), run.get("run_attempt")
        if not isinstance(run_id, int) or not isinstance(attempt, int) or attempt < 1:
            log("reuse: queue run has no valid id or attempt")
            return None
        jobs = list_jobs(api, repo, run_id, attempt)
        if problem := jobs_problem(run_id, attempt, sha, jobs):
            log(f"reuse: queue run {url} is no proof ({problem})")
            return None
        for prefix in REQUIRED_LANE_PREFIXES:
            if not any(
                str(job.get("name", "")).startswith(prefix) and job.get("conclusion") == "success"
                for job in jobs
            ):
                log(f"reuse: queue run {url} never ran the {prefix!r} lane")
                return None
        log(f"reuse: commit {sha} already proved by merge-queue run {url}")
        return url
    except LOOKUP_ERRORS as exc:
        # Every lookup failure means "run the full suite".
        log(f"reuse: lookup failed ({type(exc).__name__}: {exc}); running the normal selection")
        return None


def main(environ: Mapping[str, str] | None = None, api: Api = gh_api) -> int:
    env = os.environ if environ is None else environ
    proof = find_proof(env.get("REPO", ""), env.get("SHA", ""), api)
    lines = [f"reused={'true' if proof else 'false'}"]
    if proof:
        lines.append(f"proof_url={proof}")
    if path := env.get("GITHUB_OUTPUT"):
        with open(path, "a", encoding="utf-8") as output:
            output.write("\n".join(lines) + "\n")
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
