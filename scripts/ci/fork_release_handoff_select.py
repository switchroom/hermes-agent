#!/usr/bin/env python3
"""Fork-only: choose the published Agent image a Release Handoff run pins.

``.github/workflows/release-handoff.yml`` runs this in its ``select`` job and hands the
result to its ``pin-fleet`` job as step outputs (``found``, ``run-id``, ``sha``,
``run-url``).

``workflow_run`` (a "Fork Agent Image" run on main completed): the image is the
triggering run's. ``found=true`` only when that run uploaded
``agent-image-manifest-<head_sha>``, which the publish job does only after the
exact-SHA CI gate, the push, the digest checks and both attestations passed. A run
whose publish was skipped (docs-only push, superseded commit, ``publish=false``) ends
with a notice and pins nothing. This is what the workflow did before.

``schedule`` and ``workflow_dispatch`` (catch-up): a handoff gives up when an earlier
pin it may not supersede stays open past its wait, or on a GitHub outage, and nothing ran
it again once the blocker cleared (20 Dec 2026: fixes merged to fork main sat unshipped
for over an hour twice, until someone re-ran a handoff by hand). Catch-up finds the
newest successful "Fork Agent Image" run on main that published a manifest and pins it
when it is newer than the Agent that Fleet main pins. It applies the opener's rule for an
open pin: a pin whose revision is a strict ancestor of that image, and that is not in the
merge queue, does not stop it (the opener closes that pin as superseded at once). It does
nothing (``found=false``, success) when:

* another Release Handoff run is active and its ``pin-fleet`` job is not listed as finished
  (a run that is only watching its own pin merge does not count);
* an open Agent pin PR is in the merge queue or armed with its checks green (it is about to
  land; the next check retries), or already carries that revision or a descendant of it;
* Fleet main already pins that revision or a descendant of it.

A pin, open or on main, that diverges from fork main, or any unreadable answer, fails
the run, so a real stall stays red for the release-chain watchdog. Writes nothing; the
token needs only ``actions: read`` and ``contents: read`` here and public reads of the
Fleet repository (REST, and GraphQL for ``isInMergeQueue``).
"""

from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import time
from typing import Any, Callable, Mapping

IMAGE_WORKFLOW = "fork-agent-image.yml"
HANDOFF_WORKFLOW = "release-handoff.yml"
FLEET_REPO = "switchroom/switchroom"
FLEET_MANIFEST = "release/agent-image-manifest.json"
PIN_BRANCH_RE = re.compile(r"^release/pin-agent-[0-9a-f]{8}$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
RUN_ID_RE = re.compile(r"^[1-9][0-9]*$")
# Fork Agent Image publishes on these events only (pull requests never publish).
PUBLISHING_EVENTS = {"push", "workflow_dispatch"}
# The Release Handoff job that writes a pin; after it, the watch job only waits for a merge.
PIN_JOB = "Pin Agent in hermes-fleet"
# Newest successful image runs inspected for a manifest. Most main pushes publish, so the
# newest published image is normally the first or second run.
CANDIDATE_RUNS = 30
READ_ATTEMPTS = 3

Api = Callable[[str], Any]
GraphQL = Callable[[str], Any]


def gh_api(path: str) -> Any:
    """GET one REST path through ``gh``; bounded retries for 5xx, rate limits and network errors."""
    return gh_api_args([path])


def gh_graphql(query: str) -> Any:
    """One GraphQL read through ``gh``, with the same bounded retries."""
    return gh_api_args(["graphql", "-f", f"query={query}"])


def gh_api_args(args: list[str]) -> Any:
    for attempt in range(READ_ATTEMPTS):
        result = subprocess.run(
            ["gh", "api", *args], capture_output=True, text=True, encoding="utf-8", check=False, timeout=60
        )
        if result.returncode == 0:
            return json.loads(result.stdout)
        err = result.stderr.strip()
        transient = re.search(r"HTTP (5\d\d|429)|rate limit|timeout|timed out|connection", err, re.IGNORECASE)
        if not transient or attempt == READ_ATTEMPTS - 1:
            raise RuntimeError(err or f"gh api {args[0]} failed")
        time.sleep(2 ** (attempt + 1))
    raise AssertionError("unreachable")


def notice(message: str) -> None:
    print(f"::notice title=Release Handoff::{message}", flush=True)


def short(sha: str) -> str:
    return sha[:8]


def _list(payload: Any, key: str | None, what: str) -> list[dict[str, Any]]:
    rows = payload.get(key) if key and isinstance(payload, Mapping) else payload
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError(f"{what} response is malformed")
    return rows


def has_manifest(api: Api, repo: str, run_id: int, sha: str) -> bool:
    wanted = f"agent-image-manifest-{sha}"
    rows = _list(api(f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100"), "artifacts", "artifacts")
    return any(row.get("name") == wanted and row.get("expired") is False for row in rows)


def other_handoff_active(api: Api, repo: str, own_run_id: str) -> int | None:
    """Another handoff run whose select or pin job is not finished (one with no jobs yet counts)."""
    rows = _list(api(f"repos/{repo}/actions/workflows/{HANDOFF_WORKFLOW}/runs?per_page=50"),
                 "workflow_runs", "handoff runs")
    for row in rows:
        if row.get("status") == "completed" or str(row.get("id")) == own_run_id:
            continue
        run_id = int(row["id"])
        jobs = _list(api(f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=20"), "jobs", "handoff jobs")
        # Active unless its pin job is listed and finished: then only watch-pin can still run.
        if not any(job.get("name") == PIN_JOB and job.get("status") == "completed" for job in jobs):
            return run_id
    return None


def open_pins(api: Api, fleet: str) -> list[dict[str, Any]]:
    """Open same-repository Agent pin PRs into Fleet main."""
    found: list[dict[str, Any]] = []
    page = 1
    while True:
        rows = _list(api(f"repos/{fleet}/pulls?state=open&base=main&per_page=100&page={page}"), None, "pull requests")
        for row in rows:
            head = row.get("head") or {}
            if PIN_BRANCH_RE.match(str(head.get("ref", ""))) and (head.get("repo") or {}).get("full_name") == fleet:
                found.append(row)
        if len(rows) < 100:
            return found
        page += 1


def pinned_revision(api: Api, fleet: str, ref: str = "main") -> str:
    payload = api(f"repos/{fleet}/contents/{FLEET_MANIFEST}?ref={ref}")
    if not isinstance(payload, Mapping) or payload.get("encoding") != "base64":
        raise ValueError(f"cannot read {FLEET_MANIFEST} on {fleet}@{ref}")
    manifest = json.loads(base64.b64decode(str(payload.get("content", ""))))
    revision = manifest.get("revision") if isinstance(manifest, dict) else None
    if not isinstance(revision, str) or not SHA_RE.match(revision):
        raise ValueError(f"{fleet}@{ref} pins no valid Agent revision: {revision!r}")
    return revision


# The opener supersedes an armed pin only in these merge states (checks running or failed, or a
# conflict); an armed pin in any other state is about to enter the merge queue and is waited for.
SUPERSEDABLE_ARMED_STATES = {"BLOCKED", "DIRTY"}


def about_to_land(graphql: GraphQL, fleet: str, number: int) -> str | None:
    """Why the opener would wait for this pin rather than supersede it: queued, or armed and green."""
    owner, _, name = fleet.partition("/")
    query = (f"{{repository(owner:{json.dumps(owner)},name:{json.dumps(name)})"
             f"{{pullRequest(number:{int(number)}){{isInMergeQueue mergeStateStatus autoMergeRequest{{enabledAt}}}}}}}}")
    payload = graphql(query)
    pull = (((payload or {}).get("data") or {}).get("repository") or {}).get("pullRequest") if isinstance(payload, Mapping) else None
    if not isinstance(pull, Mapping) or not isinstance(pull.get("isInMergeQueue"), bool):
        raise ValueError(f"cannot read the merge-queue state of {fleet}#{number}")
    if pull["isInMergeQueue"]:
        return "is in the merge queue"
    if pull.get("autoMergeRequest") and pull.get("mergeStateStatus") not in SUPERSEDABLE_ARMED_STATES:
        return f"is armed and {str(pull.get('mergeStateStatus')).lower()}, about to enter the merge queue"
    return None


def relation(api: Api, repo: str, base: str, head: str) -> Any:
    payload = api(f"repos/{repo}/compare/{base}...{head}?per_page=1")
    return payload.get("status") if isinstance(payload, Mapping) else None


def open_pin_blocks(api: Api, graphql: GraphQL, repo: str, fleet: str, sha: str) -> str | None:
    """Why an open pin stops catch-up from handing ``sha`` off, or None when the opener supersedes it."""
    for row in open_pins(api, fleet):
        number = int(row["number"])
        head_sha = str((row.get("head") or {}).get("sha", ""))
        if not SHA_RE.match(head_sha):
            raise ValueError(f"Agent pin #{number} in {fleet} has no readable head commit")
        landing = about_to_land(graphql, fleet, number)
        if landing is not None:
            return f"Agent pin #{number} {landing} in {fleet}; the next catch-up check runs after it lands."
        pin = pinned_revision(api, fleet, head_sha)
        status = relation(api, repo, pin, sha)
        if status in ("identical", "behind"):
            return (f"Agent pin #{number} in {fleet} already carries Agent {short(pin)}, which contains "
                    f"{short(sha)}. Nothing to catch up.")
        if status != "ahead":
            raise ValueError(f"Agent pin #{number} pins {short(pin)}, which is not an ancestor of {short(sha)} "
                             f"(compare: {status!r})")
        notice(f"Agent pin #{number} pins the older {short(pin)}, which {short(sha)} contains; the opener supersedes it.")
    return None


def newest_published(api: Api, repo: str, pinned: str) -> dict[str, Any] | None:
    """Newest successful main image run with a manifest, newer runs first; stop at the pinned revision."""
    rows = _list(api(f"repos/{repo}/actions/workflows/{IMAGE_WORKFLOW}/runs"
                     f"?branch=main&status=success&per_page={CANDIDATE_RUNS}"), "workflow_runs", "image runs")
    for row in rows:
        sha = str(row.get("head_sha", ""))
        if (row.get("conclusion") != "success" or row.get("event") not in PUBLISHING_EVENTS
                or row.get("head_branch") != "main"
                or (row.get("head_repository") or {}).get("full_name") != repo
                or not SHA_RE.match(sha) or not RUN_ID_RE.match(str(row.get("id", "")))):
            continue
        if sha == pinned:
            return None  # everything listed after this is older than what Fleet already pins
        if has_manifest(api, repo, int(row["id"]), sha):
            return row
    return None


def select(env: Mapping[str, str], api: Api, graphql: GraphQL = gh_graphql) -> dict[str, str]:
    repo = env["GITHUB_REPOSITORY"]
    nothing = {"found": "false"}
    if env.get("EVENT_NAME") == "workflow_run":
        run_id, sha, url = env.get("SOURCE_RUN_ID", ""), env.get("SOURCE_SHA", ""), env.get("SOURCE_RUN_URL", "")
        if not RUN_ID_RE.match(run_id) or not SHA_RE.match(sha):
            raise ValueError(f"workflow_run id {run_id!r} or head_sha {sha!r} is malformed")
        if not has_manifest(api, repo, int(run_id), sha):
            notice(f"Run {url} for {sha} uploaded no agent-image-manifest-{sha} (publish skipped); nothing to pin.")
            return nothing
        return {"found": "true", "run-id": run_id, "sha": sha, "run-url": url}

    fleet = env.get("FLEET_REPO") or FLEET_REPO
    busy = other_handoff_active(api, repo, env.get("GITHUB_RUN_ID", ""))
    if busy is not None:
        notice(f"Release Handoff run {busy} is choosing or pinning an image; it pins. Nothing to catch up.")
        return nothing
    pinned = pinned_revision(api, fleet)
    run = newest_published(api, repo, pinned)
    if run is None:
        notice(f"{fleet} main pins Agent {short(pinned)}; no newer published Agent image. Nothing to catch up.")
        return nothing
    sha = str(run["head_sha"])
    ancestry = api(f"repos/{repo}/compare/{pinned}...{sha}?per_page=1")
    status = ancestry.get("status") if isinstance(ancestry, Mapping) else None
    if status in ("identical", "behind"):
        notice(f"{fleet} main pins Agent {short(pinned)}, which already contains {short(sha)}. Nothing to catch up.")
        return nothing
    if status != "ahead":
        raise ValueError(f"Agent {short(sha)} does not descend from Fleet's pinned {short(pinned)} (compare: {status!r})")
    blocked = open_pin_blocks(api, graphql, repo, fleet, sha)
    if blocked is not None:
        notice(blocked)
        return nothing
    notice(f"Catching up: Agent {short(sha)} ({run.get('html_url', '')}) is published and newer than "
           f"the pinned {short(pinned)}; handing it off.")
    return {"found": "true", "run-id": str(run["id"]), "sha": sha, "run-url": str(run.get("html_url", ""))}


def main(env: Mapping[str, str] | None = None, api: Api = gh_api, graphql: GraphQL = gh_graphql) -> int:
    env = os.environ if env is None else env
    try:
        outputs = select(env, api, graphql)
    except (RuntimeError, ValueError, KeyError, TypeError) as exc:
        print(f"::error title=Release Handoff::{str(exc).strip()[:500]}", file=sys.stderr, flush=True)
        return 1
    lines = "".join(f"{key}={value}\n" for key, value in outputs.items())
    target = env.get("GITHUB_OUTPUT")
    if target:
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(lines)
    else:
        sys.stdout.write(lines)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
