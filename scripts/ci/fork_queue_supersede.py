#!/usr/bin/env python3
"""Fork-only: cancel this PR's superseded merge-queue runs of ``Fork CI``.

When the merge queue drops or rebuilds an entry (an entry ahead failed or timed out, or
a PR left the queue), it builds a new ``gh-readonly-queue/<base>/pr-<N>-<sha>`` branch
and starts a new ``merge_group`` run for each rebuilt entry. GitHub does not cancel the
old entry's run: it keeps every hosted runner it holds until it finishes, although no
one reads its result. On 20 Dec those stale runs burned ~858 runner-minutes and starved
the rebuilt entries.

A workflow ``concurrency`` group cannot be keyed on the PR number, because Actions
expressions have no substring function to cut it out of the queue branch. So the first
step of this run's ``detect`` job does it through the API: it cancels every unfinished
``merge_group`` run of this workflow whose queue branch names the same base and PR, that
started before this run (a lower run id), on a different commit. The queue holds one
entry per PR, so such a run belongs to an entry that no longer exists.

``fork-linear-lanes.yml`` runs the same step. The workflow comes from the runner's own
``GITHUB_WORKFLOW_REF``, never from an input, so each workflow only ever cancels its own runs and a
step copied into any other workflow cancels nothing.

It never touches push, release, nightly, dispatch or pull_request runs, another PR's
entries, this run, a newer run, or a run of the same commit. A cancelled run proves
nothing: its gate fails on the cancelled jobs, and the push-reuse proof
(``fork_push_reuse.py``) accepts only a completed ``success`` run. Any API error only
logs a warning; the step is advisory.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from typing import Any, Callable, Mapping

WORKFLOW_FILE = "fork-ci.yml"
# The workflows that may run this step; each one cancels only its own runs.
WORKFLOW_FILES = frozenset({WORKFLOW_FILE, "fork-linear-lanes.yml"})
WORKFLOW_REF = re.compile(r"^[^/@]+/[^/@]+/\.github/workflows/(?P<file>[\w.-]+\.ya?ml)@.+$")
QUEUE_REF = re.compile(r"^(?:refs/heads/)?gh-readonly-queue/(?P<base>.+)/pr-(?P<pr>\d+)-[0-9a-f]{40}$")
# Every status a not-yet-finished run can be listed under.
ACTIVE_STATUSES = ("queued", "in_progress", "waiting", "pending", "requested")

Api = Callable[[str, str], Any]


def gh_api(path: str, method: str = "GET") -> Any:
    result = subprocess.run(
        ["gh", "api", "--method", method, path],
        capture_output=True, text=True, check=False, timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f"gh api {method} {path} failed")
    return json.loads(result.stdout) if result.stdout.strip() else None


def running_workflow(workflow_ref: str) -> str:
    """The workflow file of ``owner/repo/.github/workflows/<file>@<ref>``; empty when it is not one."""
    match = WORKFLOW_REF.match(workflow_ref or "")
    return match["file"] if match else ""


def queue_entry(ref: str) -> tuple[str, int] | None:
    """(base branch, PR number) of a merge-queue branch, or None for any other ref."""
    match = QUEUE_REF.match(ref or "")
    return (match["base"], int(match["pr"])) if match else None


def superseded(
    runs: list[Mapping[str, Any]], *, run_id: int, head_ref: str, head_sha: str, workflow: str = WORKFLOW_FILE,
) -> list[Mapping[str, Any]]:
    """The unfinished older queue runs of this run's PR and base, on another commit."""
    entry = queue_entry(head_ref)
    if entry is None:
        return []
    found: dict[int, Mapping[str, Any]] = {}
    for run in runs:
        rid = run.get("id")
        if (
            isinstance(rid, int)
            and rid < run_id
            and run.get("event") == "merge_group"
            and run.get("path") == f".github/workflows/{workflow}"
            and run.get("status") in ACTIVE_STATUSES
            and run.get("head_sha") != head_sha
            and queue_entry(str(run.get("head_branch") or "")) == entry
        ):
            found[rid] = run
    return [found[rid] for rid in sorted(found)]


def active_queue_runs(api: Api, repo: str, workflow: str = WORKFLOW_FILE) -> list[Mapping[str, Any]]:
    runs: list[Mapping[str, Any]] = []
    for status in ACTIVE_STATUSES:
        payload = api(
            f"repos/{repo}/actions/workflows/{workflow}/runs"
            f"?event=merge_group&status={status}&per_page=100",
            "GET",
        )
        batch = payload.get("workflow_runs") if isinstance(payload, Mapping) else None
        if not isinstance(batch, list):
            raise ValueError("workflow runs response is malformed")
        runs.extend(run for run in batch if isinstance(run, Mapping))
    return runs


def main(
    environ: Mapping[str, str] | None = None,
    api: Api = gh_api,
    log: Callable[[str], None] = print,
) -> int:
    env = os.environ if environ is None else environ
    repo = env.get("REPO", "")
    head_ref = env.get("HEAD_REF", "")
    head_sha = env.get("HEAD_SHA", "")
    workflow = running_workflow(env.get("GITHUB_WORKFLOW_REF", ""))
    if workflow not in WORKFLOW_FILES:
        log(f"::warning::supersede: {workflow!r} is not a workflow this step serves; nothing cancelled")
        return 0
    try:
        run_id = int(env.get("RUN_ID", ""))
    except ValueError:
        log("::warning::supersede: RUN_ID is not a number; nothing cancelled")
        return 0
    if queue_entry(head_ref) is None:
        log(f"supersede: {head_ref!r} is not a merge-queue branch; nothing to do")
        return 0
    try:
        stale = superseded(
            active_queue_runs(api, repo, workflow), run_id=run_id, head_ref=head_ref, head_sha=head_sha, workflow=workflow,
        )
    except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
        log(f"::warning::supersede: could not list queue runs: {exc}")
        return 0
    if not stale:
        log("supersede: no older unfinished queue run of this entry")
    for run in stale:
        url = run.get("html_url") or run.get("id")
        try:
            api(f"repos/{repo}/actions/runs/{run['id']}/cancel", "POST")
        except (RuntimeError, OSError, subprocess.TimeoutExpired, json.JSONDecodeError) as exc:
            # 409: it finished in the meantime. Anything else: leave it, never fail the run.
            log(f"::warning::supersede: could not cancel {url}: {exc}")
            continue
        log(f"::notice::Cancelled superseded queue run {url} ({run.get('head_branch')})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
