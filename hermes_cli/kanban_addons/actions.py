"""GitHub Actions evidence for two cases outside normal Kanban acceptance.

Use the caller's assignee-scoped API reader. An unprotected branch needs all
push and pull-request runs. A Checks API refusal permits only the latest
Actions job for each context, attributed to the Actions app.
"""
from __future__ import annotations

_ACTIONS_APP_ID = 15368
_UNPROTECTED_EVENTS = frozenset({"pull_request", "push"})
_GREEN_RUN_CONCLUSIONS = frozenset({"success", "skipped", "neutral"})


def unprotected_actions_runs(api, receipt: dict, repo: str, sha: str, profile_home: str | None) -> list[str]:
    """Evidence for a base branch with no required checks: every GitHub Actions
    workflow run (``pull_request`` or ``push``) on the exact head.

    The runs list reports each run's latest attempt. Fail closed: no runs is
    ``missing``; each run must be completed with a success/skipped/neutral conclusion.
    """
    receipt["evidence_source"] = "actions_runs_unprotected"
    runs = [r for r in _workflow_runs(api, repo, sha, profile_home) if r.get("event") in _UNPROTECTED_EVENTS]
    if not runs:
        receipt["detail"] = ("No repository-required checks are configured and no GitHub Actions "
                             "pull_request or push run exists on the PR head; wait for CI or "
                             "explicitly use a local-only contract for non-CI tasks.")
        return []
    outcomes = []
    for run in sorted(runs, key=lambda r: r["id"]):
        if run.get("head_sha") != sha:
            classification = "stale"
        elif run.get("status") != "completed":
            classification = "pending"
        elif run.get("conclusion") in _GREEN_RUN_CONCLUSIONS:
            classification = "success"
        elif run.get("conclusion") == "failure":
            classification = "failure"
        else:
            classification = "infra"
        outcomes.append(classification)
        receipt["checks"].append({"name": run.get("name"), "id": run["id"], "url": run.get("html_url"),
            "event": run.get("event"), "run_attempt": run.get("run_attempt"),
            "head_sha": run.get("head_sha"), "classification": classification,
            "conclusion": run.get("conclusion")})
    if any(x != "success" for x in outcomes):
        receipt["detail"] = ("No repository-required checks are configured, so every GitHub Actions run "
                             "on the PR head must be completed and green; at least one is not.")
    return outcomes


def _workflow_runs(api, repo: str, sha: str, profile_home: str | None) -> list[dict]:
    pages = api(f"repos/{repo}/actions/runs?head_sha={sha}&per_page=100",
                paginate=True, profile_home=profile_home)
    runs = [run for page in pages for run in page["workflow_runs"]]
    if len({r["id"] for r in runs}) != pages[0]["total_count"]:
        raise ValueError("Incomplete workflow-run pagination")
    return runs


def latest_jobs(api, repo: str, sha: str, profile_home: str | None) -> list[dict]:
    """Map the latest job of each name to its check run for native app matching."""
    latest: dict[str, dict] = {}
    for run in _workflow_runs(api, repo, sha, profile_home):
        pages = api(f"repos/{repo}/actions/runs/{int(run['id']):d}/jobs?per_page=100&filter=latest",
                    paginate=True, profile_home=profile_home)
        jobs = [job for page in pages for job in page["jobs"]]
        if len({job["id"] for job in jobs}) != pages[0]["total_count"]:
            raise ValueError("Incomplete workflow-job pagination")
        for job in jobs:
            name = job["name"]
            if name not in latest or job["id"] > latest[name]["id"]:
                latest[name] = {**job, "app": {"id": _ACTIONS_APP_ID}}
    return list(latest.values())


def cannot_attest(receipt: dict, app_id: int) -> bool:
    return receipt["evidence_source"] == "actions_jobs" and app_id not in (-1, _ACTIONS_APP_ID)


def record_unverifiable_check(receipt: dict, context: str, sha: str, app_id: int) -> str:
    """A context pinned to a non-Actions app cannot be attested by Actions job evidence."""
    classification = "unverifiable_app"
    receipt["checks"].append({"name": context, "head_sha": sha, "classification": classification,
                              "required_app_id": app_id})
    receipt["detail"] = (
        "This required context is pinned to a GitHub App other than GitHub Actions. GitHub "
        "refused the Checks API read (a fine-grained token cannot be granted Checks), and the "
        "GitHub Actions jobs read instead cannot attest that app's check."
    )
    receipt["recovery"] = (
        "Verify that app's check out of band; do not remove the source pin or force "
        "completion. Use kanban_block to retain the task while this is unavailable."
    )
    return classification
