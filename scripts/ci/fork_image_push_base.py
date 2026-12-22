#!/usr/bin/env python3
"""Fork-only: the newest earlier main commit whose Agent image is published, for Fork Agent Image.

A main push used to be scoped to ``github.event.before...github.sha``. When an image-changing
commit failed to publish and the next push changed no image input, that push skipped the build
and the change never shipped (#479 behind test-only #480). The detect job now scopes a push to
the newest first-parent ancestor that has a ``sha-<commit>`` tag in GHCR, so every commit since
the last published image counts.

Prints ``base=<sha>`` for ``$GITHUB_OUTPUT``. When no ancestor within ``--max-steps`` is published,
or any lookup fails, it prints the all-zero SHA, which ``push_changed_files.py`` treats as a first
push: the classifier fails open and the image rebuilds. It never prints an unverified base.

Environment: ``REPO``, ``HEAD_SHA`` (or ``GITHUB_SHA``), ``GH_TOKEN`` for ``gh api``.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import Any

REGISTRY = "https://ghcr.io"
IMAGE = "switchroom/hermes-agent"
ZERO_SHA = "0" * 40
MANIFEST_TYPES = ", ".join((
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.docker.distribution.manifest.v2+json",
))


class LookupFailed(Exception):
    """The published base cannot be established; the caller rebuilds."""


def first_parent_via_gh(repo: str, sha: str) -> str | None:
    """The first parent of ``sha`` (git data API, no file list), or None for a root commit."""
    result = subprocess.run(["gh", "api", f"repos/{repo}/git/commits/{sha}", "--jq", "[.parents[].sha]"],
                            check=False, capture_output=True, text=True, timeout=30)
    if result.returncode != 0:
        raise LookupFailed(f"reading commit {sha[:12]}: {(result.stderr or '').strip() or 'gh api failed'}")
    parents = json.loads(result.stdout or "[]")
    if not isinstance(parents, list):
        raise LookupFailed(f"commit {sha[:12]}: unexpected parents payload")
    return parents[0] if parents else None


def registry_token(image: str = IMAGE) -> str:
    """An anonymous pull token: the Agent image is public."""
    url = f"{REGISTRY}/token?scope=repository:{image}:pull"
    try:
        with urllib.request.urlopen(url, timeout=20) as response:
            token = json.load(response).get("token", "")
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise LookupFailed(f"registry token: {exc}") from exc
    if not token:
        raise LookupFailed("registry token: empty")
    return token


def tag_exists(token: str, tag: str, image: str = IMAGE,
               opener: Callable[..., Any] = urllib.request.urlopen) -> bool:
    """True on 200, False on 404; anything else is a failed lookup."""
    request = urllib.request.Request(f"{REGISTRY}/v2/{image}/manifests/{tag}", method="HEAD",
                                     headers={"Authorization": f"Bearer {token}", "Accept": MANIFEST_TYPES})
    try:
        with opener(request, timeout=20) as response:
            status = getattr(response, "status", 200)
        if status != 200:
            raise LookupFailed(f"manifest {tag}: HTTP {status}")
        return True
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise LookupFailed(f"manifest {tag}: HTTP {exc.code}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise LookupFailed(f"manifest {tag}: {exc}") from exc


def published_base(head: str, first_parent: Callable[[str], str | None], published: Callable[[str], bool],
                   max_steps: int, stop: float, clock: Callable[[], float] = time.monotonic) -> str:
    """Walk first parents from ``head`` (excluded) to the newest commit with a published image.

    ``stop`` is a ``clock()`` time: past it the walk fails open. It is a soft budget, checked between
    lookups; the workflow step also caps the whole script with ``timeout`` (fork-agent-image.yml).
    """
    sha = head
    for _ in range(max_steps):
        if clock() > stop:
            raise LookupFailed("lookup ran past its time budget")
        parent = first_parent(sha)
        if parent is None:
            raise LookupFailed("reached the root commit with no published image")
        if published(f"sha-{parent}"):
            return parent
        sha = parent
    raise LookupFailed(f"no published image in the last {max_steps} first-parent commits")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--max-steps", type=int, default=40)
    parser.add_argument("--budget-seconds", type=float, default=60.0)
    args = parser.parse_args(argv)
    repo = os.environ.get("REPO") or os.environ.get("GITHUB_REPOSITORY") or ""
    head = os.environ.get("HEAD_SHA") or os.environ.get("GITHUB_SHA") or ""
    stop = time.monotonic() + args.budget_seconds  # the token fetch counts against the budget too
    try:
        if not repo or not head:
            raise LookupFailed("no repository or head commit in the environment")
        token = registry_token()
        base = published_base(head, lambda sha: first_parent_via_gh(repo, sha),
                              lambda tag: tag_exists(token, tag), args.max_steps, stop)
    except Exception as exc:  # health: allow BLE001 -- any doubt rebuilds; a crash here would skip the image
        print(f"::warning::fork_image_push_base: {exc} - failing open; the image rebuilds", file=sys.stderr)
        print(f"base={ZERO_SHA}")
        return 0
    print(f"Scoping the push to {base[:12]}...{head[:12]} (newest published Agent image)", file=sys.stderr)
    print(f"base={base}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
