"""Small, testable policy helpers for the CI orchestrator workflow."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Mapping

FORK = "switchroom/hermes-agent"

# These products are not shipped in the fork's Linux runtime image. All other
# selected lanes, including Python/runtime E2E and bundled web/TUI JS, still gate it.
_NON_IMAGE_JOBS = frozenset({
    "native-install-tests",
    "tests-os", "installer-tests", "rust-tests", "bootstrap-installer",
    "e2e-desktop", "e2e-desktop-core", "e2e-desktop-update", "docs-site",
})

_FORK_IMAGE_WORKFLOW = ".github/workflows/fork-agent-image.yml"
# The final Docker stage copies the build context, including runtime Python and
# the browser-hosted Desktop. Only known .dockerignore exclusions may skip it;
# upstream's slow-PR path list deliberately does not cover every image input.
_FORK_NON_IMAGE_PREFIXES = (
    ".github/", "tests/", "website/", "nix/", "packaging/", "plans/", ".plans/",
)
_FORK_NON_IMAGE_FILES = {
    "flake.nix", "flake.lock", ".gitignore", ".gitmodules", ".envrc",
    ".gitattributes", ".hadolint.yaml", ".mailmap",
}
_FORK_UPGRADE_UNRELATED_PREFIXES = (
    "gateway/platforms/", "plugins/kanban/", "tests/agent/test_",
    "tests/gateway/platforms/test_", "website/docs/",
)


_INSTRUCTION_FILES = frozenset({
    "agents.md", "agents.override.md", "claude.md", "claude.local.md", ".cursorrules",
    ".hermes.md", "hermes.md", "memory.md", "skill.md", "soul.md", "user.md",
})
_INSTRUCTION_DIRS = {(".claude", "rules"), (".cursor", "rules")}


def is_agent_instruction(path: Path) -> bool:
    """Recognize instruction and identity files independently of their location."""
    if path.name.casefold() in _INSTRUCTION_FILES:
        return True
    parents = tuple(part.casefold() for part in path.parts[:-1])
    return any(pair in _INSTRUCTION_DIRS for pair in pairwise(parents))


def _fork_image_input(path: str) -> bool:
    if path == _FORK_IMAGE_WORKFLOW or path.startswith("tests/docker/"):
        return True
    if path.startswith(("skills/", "optional-skills/")):
        return True  # .dockerignore keeps their Markdown as runtime inputs.
    if path.startswith("apps/"):
        return path.startswith(("apps/shared/", "apps/desktop/"))
    return not (
        path.startswith(_FORK_NON_IMAGE_PREFIXES)
        or path in _FORK_NON_IMAGE_FILES
        or path.endswith(".md")
    )


def is_fork(argv: list[str] | None = None, environ: Mapping[str, str] | None = None) -> bool:
    """Explicit fork mode, or the maintained fork's Actions repository identity."""
    argv = sys.argv[1:] if argv is None else argv
    env = os.environ if environ is None else environ
    return "--fork" in argv or (env.get("REPO") or env.get("GITHUB_REPOSITORY") or "") == FORK


def apply_fork_classification(files: list[str], lanes: Mapping[str, bool]) -> dict[str, bool]:
    """Apply the maintained fork's image and upgrade policy to shared lanes.

    Shared path classification stays in classify_changes. These decisions are
    deployment policy for the fork's smaller runners and image contents.
    """
    result = dict(lanes)
    result["upgrade"] = not files or any(
        not path.startswith(_FORK_UPGRADE_UNRELATED_PREFIXES) for path in files
    )
    ci_change = any(path.startswith("scripts/ci/") for path in files)
    if ci_change:
        # A classifier/policy edit runs every test lane. The review gates are not test lanes:
        # ci_review stays keyed on its own files (fork_review_files), so a same-repo PR that
        # touches only scripts/ci/ is not mistaken for one whose file list is unknown.
        for lane in result:
            if lane not in {"mcp_catalog", "ci_review", "upgrade"}:
                result[lane] = True
    result["docker"] = not files or any(_fork_image_input(path) for path in files)
    return result


@dataclass(frozen=True)
class NeedsSummary:
    """The compact job-result map and jobs that prevent a passing gate."""

    compact: dict[str, str]
    failed: list[str]


def should_cancel_in_progress(event_name: str, repository: str, ref: str) -> bool:
    """Supersede PRs everywhere and only main pushes in the maintained fork."""
    return event_name == "pull_request" or (
        event_name == "push"
        and repository == "switchroom/hermes-agent"
        and ref == "refs/heads/main"
    )


def _label_exempt_files(lanes: Mapping[str, str]) -> bool:
    """A same-repo PR's CI-review files skip the label unless one is a ``.pth``.

    A missing, malformed or empty file list fails closed (label required):
    the classifier sends ``[]`` when it could not list the PR's files, and
    then turns every lane on, so an empty list means "unknown", not "none".
    """
    try:
        files = json.loads(lanes.get("ci_review_files", ""))
    except (TypeError, json.JSONDecodeError):
        return False
    if not files or not isinstance(files, list) or not all(isinstance(path, str) for path in files):
        return False
    return not any(path.endswith(".pth") for path in files)


_ALL_JOBS = (
    "detect", "tests", "catalog-tests", "native-install-tests", "tests-os", "lint", "js-tests",
    "installer-tests", "rust-tests", "bootstrap-installer", "e2e-desktop-core",
    "e2e-desktop-update", "docs-site", "repo-guards", "review-labels", "osv-scanner",
    "remote-backends", "upstream-ancestry",
)

# Fork only: Nous ancestry matters where a commit lands or is about to land. A PR's
# test merge is always a true merge, so pull_request runs cannot see a squash.
_ANCESTRY_EVENTS = frozenset({"merge_group", "push", "schedule", "workflow_dispatch"})


def selected_jobs(
    lanes: Mapping[str, str], repository: str, event_name: str, *, release: bool = False,
    head_repository: str = "",
    reused: bool = False,
    tests_reused: bool = False,
) -> dict[str, bool]:
    """One applicability decision consumed by both CI jobs and their gate.

    ``reused`` means a push to main whose exact commit already passed this
    workflow as a merge-queue run (scripts/ci/fork_push_reuse.py): every lane
    already ran on those bytes, so only the cheap always-on guards repeat.

    ``tests_reused`` means a merge-queue run whose exact tree already passed the
    Python test lane in an earlier run (scripts/ci/fork_queue_reuse.py): that
    one lane is not repeated, every other lane runs as before.

    ``head_repository`` is the PR head repository. On the fork, a same-repo
    PR's CI edits no longer need the ``ci-reviewed`` label: only people with
    write access can push a same-repo branch, and the label was applied by
    that same account. Those PRs merge on an APPROVE review plus green CI.
    Cross-repo PRs, or an unknown head (fails closed), still need the label.
    The MCP catalog, critical supply-chain findings and any ``.pth`` file
    (runs code at interpreter start) keep the label for every PR.
    """

    def on(lane: str) -> bool:
        return lanes.get(lane) == "true"

    fork = repository == FORK
    pr = event_name == "pull_request"
    product = on("python_prod") or on("frontend")
    # Unshipped surfaces stay upstream-owned. A full sync that turns every
    # classifier lane true must not schedule them on the fork. ``release`` does
    # not opt the fork back in; image publication is its own dispatch.
    _ = release
    if reused and fork and event_name == "push":
        return {
            name: name in {"detect", "repo-guards", "upstream-ancestry"}
            for name in _ALL_JOBS
        }
    return {
        "detect": True,
        "tests": on("python") and not (tests_reused and fork and event_name == "merge_group"),
        "catalog-tests": on("catalog"),
        "native-install-tests": False,
        "tests-os": on("python") and not fork,
        "lint": on("python") or on("frontend"),
        "js-tests": on("frontend"),
        "installer-tests": on("installer") and not fork,
        "rust-tests": on("rust") and not fork,
        "bootstrap-installer": on("bootstrap") and not fork,
        "e2e-desktop-core": product and not fork,
        "e2e-desktop-update": product and not fork,
        "docs-site": on("site") and not fork,
        # One always-required job contains the repository/runtime/security guards.
        "repo-guards": True,
        "review-labels": pr and (
            on("mcp_catalog")
            or (on("ci_review") and not (
                fork and head_repository == FORK and _label_exempt_files(lanes)
            ))
        ),
        "osv-scanner": not fork or on("uv_lock") or on("npm_lock") or on("deps"),
        "remote-backends": on("remote_backends"),
        "upstream-ancestry": fork and event_name in _ANCESTRY_EVENTS,
    }


def image_selected_jobs(selected: Mapping[str, bool]) -> dict[str, bool]:
    return {name: required for name, required in selected.items() if name not in _NON_IMAGE_JOBS}


def evaluate_needs(
    needs: Mapping[str, Mapping[str, str]],
    selected: Mapping[str, bool],
    *,
    critical_findings: bool = False,
) -> NeedsSummary:
    """Every expected job must report; a selected one must succeed."""
    compact = {name: info.get("result", "missing") for name, info in needs.items()}
    if not selected or any(type(value) is not bool for value in selected.values()):
        return NeedsSummary(compact=compact, failed=["selected_jobs"])
    applicable = dict(selected)
    if critical_findings:
        applicable["review-labels"] = True
    failed = [
        name
        for name, required in applicable.items()
        if compact.get(name)
        not in ({"success"} if required else {"success", "skipped"})
    ]
    failed.extend(
        name
        for name, result in compact.items()
        if name not in applicable and result != "success"
    )
    return NeedsSummary(compact=compact, failed=failed)


def main() -> int:
    if "--select" in sys.argv[1:]:
        lanes = json.loads(os.environ.get("LANES", "{}"))
        selected = selected_jobs(
            lanes, os.environ.get("REPO", ""), os.environ.get("EVENT_NAME", ""),
            release=os.environ.get("RELEASE") == "true",
            head_repository=os.environ.get("HEAD_REPO", ""),
            reused=os.environ.get("REUSED") == "true",
            tests_reused=os.environ.get("TESTS_REUSED") == "true",
        )
        out = "selected_jobs=" + json.dumps(selected, separators=(",", ":"))
        print(out)
        if path := os.environ.get("GITHUB_OUTPUT"):
            with open(path, "a", encoding="utf-8") as output:
                output.write(out + "\n")
        return 0
    needs = json.load(sys.stdin)
    try:
        selected = json.loads(os.environ.get("SELECTED_JOBS", "{}"))
    except json.JSONDecodeError:
        selected = {}
    if "--image" in sys.argv[1:]:
        selected = image_selected_jobs(selected)
    summary = evaluate_needs(
        needs, selected, critical_findings=os.environ.get("CRITICAL_FINDINGS") == "true"
    )
    needs_json = json.dumps(summary.compact, separators=(",", ":"))
    print(f"needs-json={needs_json}")
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as output:
            output.write(f"needs-json={needs_json}\n")
    for name, result in sorted(summary.compact.items()):
        icon = "✅" if name not in summary.failed else "❌"
        print(f"{icon} {name}: {result}")
    if summary.failed:
        print(
            f"::error::{len(summary.failed)} job(s) did not pass: "
            f"{', '.join(summary.failed)}"
        )
        return 1
    print("All selected checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
