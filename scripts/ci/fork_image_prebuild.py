#!/usr/bin/env python3
"""Fork-only: build the Agent image in the merge queue and promote it when it lands on main.

The merge queue tests one commit per entry and then fast-forwards ``main`` to that very
commit (method MERGE: the push SHA is the ``merge_group`` head SHA). Building the image
only after that push put six to sixteen minutes of build, scan and push between "merged"
and the Release Handoff. ``.github/workflows/fork-agent-image.yml`` now builds and scans
the queue commit while ``Fork CI`` tests it, and the push only promotes that image.

Subcommands (each reads ``REPO`` and ``SHA`` from the environment):

``wait-for-queue-ci``
    Merge-queue side, after the build and scan, before any registry access. Polls until
    the queue's ``Fork CI`` run of this exact commit is a complete proof (the same proof
    ``fork_push_reuse.find_proof`` gives the push run), and exits 0. A queue run that
    ended any other way (failed, cancelled because the entry was rebuilt or ejected)
    exits 1 at once, so nothing is pushed for a commit that will not land; so does the
    timeout.

``find``
    Push side, without registry rights. Looks for the queue's image run of this exact
    commit, waits while it is still running, and writes ``found=true``, ``run-id`` and
    ``run-url`` to ``$GITHUB_OUTPUT`` only when that run completed ``success``, its
    queue build job succeeded, it uploaded ``agent-image-prebuild-<sha>``, and the queue
    CI proof of the commit still holds. Anything else, including any API error, writes
    ``found=false`` and the workflow builds on the push as before. Always exits 0.

``verify-proof``
    Promotion gate, right before registry login: exits 0 only when the queue CI proof of
    this exact commit holds.

``record`` / ``check-record``
    Write the queue build's ``prebuild.json`` (repository, revision, pushed digest,
    scanned image ID, build run), and on the push side validate it against this commit
    and print ``digest=`` / ``image-id=`` / ``build-run-url=`` lines for ``$GITHUB_OUTPUT``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, Mapping

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci.fork_push_reuse import find_proof
from scripts.ci.fork_queue_reuse import (
    LOOKUP_ERRORS,
    QUEUE_BRANCH_PREFIX,
    SHA_RE,
    WORKFLOW_PATH as CI_WORKFLOW_PATH,
    Api,
    gh_api,
    list_jobs,
    list_runs,
)

IMAGE_WORKFLOW_FILE = "fork-agent-image.yml"
IMAGE_WORKFLOW_PATH = ".github/workflows/fork-agent-image.yml"
QUEUE_BUILD_JOB = "Build Agent image in the merge queue"
ARTIFACT_PREFIX = "agent-image-prebuild-"
RECORD_SCHEMA = 1
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
REPOSITORY_RE = re.compile(r"^ghcr\.io/[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*$")

Log = Callable[[str], None]


def _quiet(_message: str) -> None:
    return None


def _queue_runs(api: Api, repo: str, sha: str, workflow_file: str, workflow_path: str) -> list[dict[str, Any]]:
    """This repository's merge-queue runs of one workflow for exactly ``sha``."""
    payload = api(f"repos/{repo}/actions/workflows/{workflow_file}/runs?event=merge_group&head_sha={sha}&per_page=100")
    runs = payload.get("workflow_runs") if isinstance(payload, Mapping) else None
    if not isinstance(runs, list) or not all(isinstance(run, dict) for run in runs):
        raise ValueError("workflow runs response is malformed")
    return [
        run
        for run in runs
        if run.get("event") == "merge_group"
        and run.get("head_sha") == sha
        and run.get("path") == workflow_path
        and str(run.get("head_branch", "")).startswith(QUEUE_BRANCH_PREFIX)
        and (run.get("repository") or {}).get("full_name") == repo
        and (run.get("head_repository") or {}).get("full_name") == repo
    ]


def _newest(runs: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not runs:
        return None
    return max(runs, key=lambda r: (str(r.get("created_at", "")), int(r.get("id", 0) or 0)))


def queue_ci_state(repo: str, sha: str, api: Api = gh_api, log: Log = print) -> str:
    """``passed``, ``failed`` or ``pending`` for the queue's Fork CI run of ``sha``."""
    newest = _newest([
        run for run in list_runs(api, repo, f"event=merge_group&head_sha={sha}&per_page=100")
        if run.get("event") == "merge_group"
        and run.get("head_sha") == sha
        and run.get("path") == CI_WORKFLOW_PATH
        and str(run.get("head_branch", "")).startswith(QUEUE_BRANCH_PREFIX)
        and (run.get("repository") or {}).get("full_name") == repo
        and (run.get("head_repository") or {}).get("full_name") == repo
    ])
    if newest is None or newest.get("status") != "completed":
        return "pending"
    if newest.get("conclusion") != "success":
        log(f"prebuild: queue CI run {newest.get('html_url')} ended {newest.get('conclusion')}")
        return "failed"
    return "passed" if find_proof(repo, sha, api, log) else "failed"


def wait_for_queue_ci(
    repo: str,
    sha: str,
    api: Api = gh_api,
    *,
    timeout_seconds: float,
    interval_seconds: float,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    log: Log = print,
) -> bool:
    """True once the queue CI proof of ``sha`` holds; False when it cannot or on timeout."""
    if not SHA_RE.match(sha):
        log(f"prebuild: {sha!r} is not a full commit SHA")
        return False
    deadline = clock() + timeout_seconds
    while True:
        try:
            state = queue_ci_state(repo, sha, api, log)
        except LOOKUP_ERRORS as exc:
            # An API blip is not a verdict; the deadline still bounds the wait.
            log(f"prebuild: queue CI lookup failed ({type(exc).__name__}: {exc}); retrying")
            state = "pending"
        if state == "passed":
            log(f"prebuild: queue CI proved {sha}; registry access may start")
            return True
        if state == "failed":
            log(f"prebuild: queue CI did not prove {sha}; nothing is pushed")
            return False
        remaining = deadline - clock()
        if remaining <= 0:
            log(f"prebuild: queue CI for {sha} still unfinished at the timeout; nothing is pushed")
            return False
        sleep(min(interval_seconds, remaining))


def _has_artifact(api: Api, repo: str, run_id: int, sha: str) -> bool:
    payload = api(f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100")
    rows = payload.get("artifacts") if isinstance(payload, Mapping) else None
    if not isinstance(rows, list):
        raise ValueError("artifacts response is malformed")
    wanted = f"{ARTIFACT_PREFIX}{sha}"
    return any(isinstance(row, dict) and row.get("name") == wanted and row.get("expired") is False for row in rows)


def _build_job_problem(jobs: list[dict[str, Any]], run_id: int, attempt: int, sha: str) -> str | None:
    matching = [job for job in jobs if job.get("name") == QUEUE_BUILD_JOB]
    if len(matching) != 1:
        return f"{len(matching)} {QUEUE_BUILD_JOB!r} jobs"
    job = matching[0]
    if job.get("run_id") != run_id or job.get("run_attempt") != attempt or job.get("head_sha") != sha:
        return "the build job belongs to another run, attempt or commit"
    if job.get("status") != "completed" or job.get("conclusion") != "success":
        return f"the build job is {job.get('status')}/{job.get('conclusion')}"
    return None


def find_prebuilt(
    repo: str,
    sha: str,
    api: Api = gh_api,
    *,
    timeout_seconds: float,
    interval_seconds: float,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    log: Log = print,
) -> dict[str, str] | None:
    """The queue image run that built ``sha`` (``run-id``, ``run-url``), or None. Never raises."""
    try:
        if not SHA_RE.match(sha):
            log(f"prebuild: {sha!r} is not a full commit SHA")
            return None
        deadline = clock() + timeout_seconds
        while True:
            run = _newest(_queue_runs(api, repo, sha, IMAGE_WORKFLOW_FILE, IMAGE_WORKFLOW_PATH))
            if run is None:
                log(f"prebuild: no merge-queue image run for {sha} (not a queue merge); building on the push")
                return None
            url = str(run.get("html_url", ""))
            if run.get("status") == "completed":
                break
            remaining = deadline - clock()
            if remaining <= 0:
                log(f"prebuild: queue image run {url} still {run.get('status')} at the timeout; building on the push")
                return None
            log(f"prebuild: queue image run {url} is {run.get('status')}; waiting ({remaining:.0f}s left)")
            sleep(min(interval_seconds, remaining))
        if run.get("conclusion") != "success":
            log(f"prebuild: queue image run {url} ended {run.get('conclusion')}; building on the push")
            return None
        run_id, attempt = run.get("id"), run.get("run_attempt")
        if not isinstance(run_id, int) or not isinstance(attempt, int) or attempt < 1:
            log("prebuild: queue image run has no valid id or attempt; building on the push")
            return None
        if problem := _build_job_problem(list_jobs(api, repo, run_id, attempt), run_id, attempt, sha):
            log(f"prebuild: queue image run {url} is no prebuild ({problem}); building on the push")
            return None
        if not _has_artifact(api, repo, run_id, sha):
            log(f"prebuild: queue image run {url} has no {ARTIFACT_PREFIX}{sha} artifact; building on the push")
            return None
        if not find_proof(repo, sha, api, log):
            log(f"prebuild: no queue CI proof for {sha}; building on the push")
            return None
        log(f"prebuild: promoting the image queue run {url} built and scanned for {sha}")
        return {"run-id": str(run_id), "run-url": url}
    except LOOKUP_ERRORS as exc:
        log(f"prebuild: lookup failed ({type(exc).__name__}: {exc}); building on the push")
        return None


def write_record(path: Path, *, repository: str, revision: str, digest: str, image_id: str,
                 run_id: str, run_attempt: str, run_url: str) -> None:
    for value, pattern, label in ((repository, REPOSITORY_RE, "repository"), (revision, SHA_RE, "revision"),
                                  (digest, DIGEST_RE, "digest"), (image_id, DIGEST_RE, "image ID")):
        if not pattern.fullmatch(value):
            raise ValueError(f"invalid {label}: {value!r}")
    record = {
        "schema_version": RECORD_SCHEMA,
        "repository": repository,
        "revision": revision,
        "digest": digest,
        "image_id": image_id,
        "build_run_id": int(run_id),
        "build_run_attempt": int(run_attempt),
        "build_run_url": run_url,
    }
    path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def check_record(path: Path, *, repository: str, revision: str, run_id: str) -> dict[str, str]:
    """Validate a downloaded ``prebuild.json`` against the commit being promoted."""
    record = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(record, dict) or record.get("schema_version") != RECORD_SCHEMA:
        raise ValueError("prebuild record has an unknown schema")
    expected = {"repository": repository, "revision": revision, "build_run_id": int(run_id)}
    for key, value in expected.items():
        if record.get(key) != value:
            raise ValueError(f"prebuild record {key} is {record.get(key)!r}, expected {value!r}")
    for key in ("digest", "image_id"):
        if not isinstance(record.get(key), str) or not DIGEST_RE.fullmatch(record[key]):
            raise ValueError(f"prebuild record has an invalid {key}")
    return {"digest": record["digest"], "image-id": record["image_id"], "build-run-url": str(record.get("build_run_url", ""))}


def _write_outputs(lines: list[str], env: Mapping[str, str]) -> None:
    print("\n".join(lines))
    if path := env.get("GITHUB_OUTPUT"):
        with open(path, "a", encoding="utf-8") as output:
            output.write("\n".join(lines) + "\n")


def main(argv: list[str] | None = None, environ: Mapping[str, str] | None = None, api: Api = gh_api) -> int:
    env = os.environ if environ is None else environ
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    wait = sub.add_parser("wait-for-queue-ci")
    wait.add_argument("--timeout-minutes", type=float, default=60.0)
    wait.add_argument("--interval-seconds", type=float, default=15.0)
    find = sub.add_parser("find")
    find.add_argument("--timeout-minutes", type=float, default=25.0)
    find.add_argument("--interval-seconds", type=float, default=15.0)
    sub.add_parser("verify-proof")
    record = sub.add_parser("record")
    check = sub.add_parser("check-record")
    for each in (record, check):
        each.add_argument("--path", type=Path, required=True)
        each.add_argument("--repository", required=True)
        each.add_argument("--run-id", required=True)
    record.add_argument("--digest", required=True)
    record.add_argument("--image-id", required=True)
    record.add_argument("--run-attempt", required=True)
    record.add_argument("--run-url", required=True)
    args = parser.parse_args(argv)
    repo, sha = env.get("REPO", ""), env.get("SHA", "")

    if args.command == "wait-for-queue-ci":
        ok = wait_for_queue_ci(repo, sha, api, timeout_seconds=args.timeout_minutes * 60,
                               interval_seconds=args.interval_seconds)
        return 0 if ok else 1
    if args.command == "find":
        found = find_prebuilt(repo, sha, api, timeout_seconds=args.timeout_minutes * 60,
                              interval_seconds=args.interval_seconds)
        lines = [f"found={'true' if found else 'false'}"]
        if found:
            lines += [f"run-id={found['run-id']}", f"run-url={found['run-url']}"]
        _write_outputs(lines, env)
        return 0
    if args.command == "verify-proof":
        return 0 if SHA_RE.match(sha) and find_proof(repo, sha, api) else 1
    try:
        if args.command == "record":
            write_record(args.path, repository=args.repository, revision=sha, digest=args.digest,
                         image_id=args.image_id, run_id=args.run_id, run_attempt=args.run_attempt,
                         run_url=args.run_url)
            return 0
        values = check_record(args.path, repository=args.repository, revision=sha, run_id=args.run_id)
    except (OSError, ValueError, TypeError, json.JSONDecodeError) as exc:
        print(f"::error::prebuild record: {exc}", file=sys.stderr)
        return 1
    _write_outputs([f"{key}={value}" for key, value in values.items()], env)
    return 0


if __name__ == "__main__":
    sys.exit(main())
