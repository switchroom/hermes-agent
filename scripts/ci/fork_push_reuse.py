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
  ``skipped``, with the Python test, lint and JS lanes each present and green. The one
  exception is a queue run that itself skipped the Python tests because the identical
  tree had already passed them (scripts/ci/fork_queue_reuse.py): this step then looks
  that proof up again for the pushed commit and accepts nothing less.

Anything else (no queue run, an admin push, a failed or partial run, an API error) fails
closed: ``reused=false`` and the push runs the full normal selection. Nothing here reads
a check run or a PR comment; the proof is the Actions run and its job records.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Callable, Mapping

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci.fork_queue_reuse import (
    LOOKUP_ERRORS,
    QUEUE_BRANCH_PREFIX,
    SHA_RE,
    WORKFLOW_FILE,
    WORKFLOW_PATH,
    Api,
    find_tests_proof,
    gh_api,
    jobs_problem,
    list_jobs,
    list_runs,
)

# Each lane must have run (not just been skipped) in the queue run: a queue run that
# selected nothing proves nothing about the pushed tree. The Python tests alone may
# instead be proven for the identical tree by another run (fork_queue_reuse.py).
TESTS_LANE_PREFIX = "Python tests / Run tests"
REQUIRED_LANE_PREFIXES = (TESTS_LANE_PREFIX, "Python lints", "JS & TS checks")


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
            if any(
                str(job.get("name", "")).startswith(prefix) and job.get("conclusion") == "success"
                for job in jobs
            ):
                continue
            # The queue run may have skipped the Python tests on another run's proof of this
            # exact tree. Look that proof up again here; the queue run's word is not enough.
            if prefix == TESTS_LANE_PREFIX and find_tests_proof(repo, sha, api, exclude_run_id=run_id, log=log):
                continue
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
