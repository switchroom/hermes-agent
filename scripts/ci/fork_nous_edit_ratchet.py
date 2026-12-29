#!/usr/bin/env python3
"""Fork-only guard: a PR must not raise the number of edited Nous product files.

The fork's goal is stock Nous plus fork-only files, plugins and fleet config. An "edited Nous
product file" is a path that exists at the Nous merge base and differs (modified or deleted) at a
fork commit, outside tests (any test folder or test file), contributor records, docs and lockfiles (``is_product``). Skills and
other Markdown the image ships count; only doc folders, top-level Markdown and per-folder
README/AGENTS-type files are left out. The count is
taken against ``git merge-base <commit> <Nous main>``.

On a pull request (checked out as GitHub's merge commit: HEAD^1 is the base tip) the count at
HEAD must not exceed the count at HEAD^1, unless the PR body names a Nous issue or PR
(``NousResearch/hermes-agent#123`` or a github.com/NousResearch/hermes-agent/issues|pull/123
URL). The body is read from the API when a token is present, so editing the body and re-running
the job is enough.

Never blocks:
- a Nous sync: the PR brings NousResearch commits, so HEAD's merge base with Nous main differs
  from HEAD^1's (the count then moves with Nous, not with fork edits);
- a run where Nous main could not be fetched (warning, nothing to compare against).
Release pins are Fleet PRs and never run this workflow.

Exit 0 pass, 1 the count rose without a Nous reference, 2 usage or git error.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import re
import subprocess
import sys
import urllib.request

NOUS_REF = re.compile(
    r"NousResearch/hermes-agent#\d+"
    r"|github\.com/NousResearch/hermes-agent/(?:issues|pull)/\d+",
    re.IGNORECASE,
)
NON_PRODUCT_PREFIXES = ("tests/", "contributors/", "docs/", "apps/docs/", "website/")
NON_PRODUCT_SUFFIXES = (".lock", "package-lock.json", "pnpm-lock.yaml")
DOC_NAMES = frozenset({"README.md", "CHANGELOG.md", "CONTRIBUTING.md", "AGENTS.md", "AGENT.md", "CLAUDE.md"})


class GitError(RuntimeError):
    pass


def git(*args: str) -> str:
    try:
        result = subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8",
                                check=False, timeout=120)
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git {' '.join(args)}: timed out") from exc
    if result.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {result.stderr.strip()}")
    return result.stdout


TEST_DIRS = frozenset({"tests", "test", "__tests__", "tests-js"})
TEST_NAME = re.compile(r"(^test_.*\.py$|^conftest\.py$|\.(test|spec)\.[A-Za-z0-9]+$)")


def is_product(path: str) -> bool:
    if path.startswith(NON_PRODUCT_PREFIXES) or path.endswith(NON_PRODUCT_SUFFIXES):
        return False
    *folders, name = path.split("/")
    if TEST_DIRS.intersection(folders) or TEST_NAME.search(name):
        return False
    top_level_doc = "/" not in path and name.endswith((".md", ".mdx"))
    return not top_level_doc and name not in DOC_NAMES


def merge_base(commit: str, upstream: str) -> str:
    return git("merge-base", commit, upstream).strip()


def edited_nous_files(commit: str, base: str) -> set[str]:
    out = git("diff", "--no-renames", "--name-only", "--diff-filter=MDT", base, commit)
    return {path for path in out.splitlines() if path and is_product(path)}


def added_fork_files(commit: str, base: str) -> set[str]:
    out = git("diff", "--no-renames", "--name-only", "--diff-filter=A", base, commit)
    return {path for path in out.splitlines() if path.endswith(".py") and is_product(path)}


def names_nous_reference(body: str | None) -> bool:
    return bool(body and NOUS_REF.search(body))


def pr_body(repo: str | None, number: str | None, token: str | None, fallback: str | None) -> str | None:
    """The PR's current body (so an edit plus a re-run counts); the event's copy if the API fails."""
    if repo and number and token:
        request = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/pulls/{number}",
            headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(request, timeout=15) as response:
                return json.load(response).get("body") or ""
        except (OSError, ValueError, http.client.HTTPException):
            pass
    return fallback


def judge(base: str, head: str, upstream: str, body: str | None) -> tuple[int, str]:
    base_mb, head_mb = merge_base(base, upstream), merge_base(head, upstream)
    if base_mb != head_mb:
        return 0, (f"Nous sync: this PR moves the Nous merge base {base_mb[:12]} -> {head_mb[:12]}; "
                   "the edited-file count is not compared.")
    before, after = edited_nous_files(base, base_mb), edited_nous_files(head, head_mb)
    added, restored = sorted(after - before), sorted(before - after)
    summary = f"Edited Nous product files: {len(before)} -> {len(after)} (merge base {base_mb[:12]})."
    lines = [summary, f"Fork-added Python product modules (not counted above): {len(added_fork_files(head, head_mb))}."]
    if restored:
        lines.append("Back to stock: " + ", ".join(restored))
    if added:
        lines.append("Newly edited: " + ", ".join(added))
    if len(after) <= len(before):
        return 0, "\n".join(lines)
    if names_nous_reference(body):
        lines.append("Allowed: the PR body names a Nous issue or PR.")
        return 0, "\n".join(lines)
    lines.append(
        "The count rose. Put the change in a fork-only file, plugin or fleet config, or name the Nous "
        "issue or PR it tracks in the PR body (NousResearch/hermes-agent#<n>) and re-run this job.")
    return 1, "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base", default="HEAD^1")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--upstream", default="refs/remotes/upstream/main")
    args = parser.parse_args(argv)
    try:
        git("rev-parse", "--verify", "--quiet", args.upstream + "^{commit}")
    except GitError:
        print(f"::warning title=Nous edit count::{args.upstream} is missing; nothing to compare against")
        return 0
    body = pr_body(os.environ.get("GITHUB_REPOSITORY"), os.environ.get("PR_NUMBER"),
                   os.environ.get("GITHUB_TOKEN"), os.environ.get("PR_BODY"))
    try:
        code, message = judge(args.base, args.head, args.upstream, body)
    except GitError as exc:
        print(f"::error title=Nous edit count::{exc}")
        return 2
    print(message)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as handle:
            handle.write("### Edited Nous product files\n\n" + message.replace("\n", "\n\n") + "\n")
    if code:
        print("::error title=Nous edit count::" + message.splitlines()[0] + " The count rose without a Nous reference.")
    return code


if __name__ == "__main__":
    sys.exit(main())
