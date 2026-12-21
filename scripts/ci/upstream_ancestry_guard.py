#!/usr/bin/env python3
"""Fork-only guard: a Nous sync must keep NousResearch main as a git ancestor.

A Nous sync PR is a merge commit whose second parent is NousResearch main. If
it lands as a squash (or rebase), fork main gets the content but not the
ancestry: ``git merge-base`` stays at the previous sync, GitHub reports the
fork thousands of commits behind, and the next sync replays every upstream
commit it already applied. That happened to #412 on 2026-12-20 (Melbourne):
the merge queue's method was SQUASH.

Two checks, both read-only:

``queue``  (merge_group, the only hard gate) Reads the commit graph and fails
           the merge-queue entry when the queued PR brings NousResearch commits
           that the queue commit would not contain as ancestors, i.e. the queue
           is about to squash a sync. Nothing lands. If NousResearch main could
           not be fetched, an entry still passes when the graph alone proves it
           brings no foreign ancestry (the queue commit contains the PR head, or
           every merge in the PR only merges fork main back in); anything else
           fails, since it cannot be proven safe.

``main``   (push to main, nightly, dispatch; alert only with ``--alert-only``)
           Walks first-parent history to the newest commit whose subject has a
           sync bot's exact title format and reports loudly when the upstream
           commit it names is not an ancestor. Subjects are text, so this never
           holds the image or a release; it tells the operator to repair.

Exit 0 pass (or alert-only), 1 guard failure, 2 usage or git error (fail closed).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass

# The exact titles the sync flows produce (a squash appends " (#N)"); a merge
# commit of a sync branch names the SHA in the branch. Anything else, including
# an ordinary PR that ports a newer upstream fix and cites its SHA, is not a claim.
_SHA = r"(?P<sha>[0-9a-f]{7,40})"
_SYNC_TITLES = tuple(re.compile(pattern) for pattern in (
    # scripts/ci/fork_nous_sync.py (fork-nous-sync.yml)
    rf"^Align with Nous main {_SHA} \(Nous upstream sync, automated\)(?: \(#\d+\))?$",
    # the private fleet repository's reconcile-nous-upstream script
    rf"^chore\(core\): reconcile Nous upstream {_SHA}(?: \(#\d+\))?$",
    # conflict-resolved alignment on a house/reconcile-nous-<sha> branch
    rf"^Nous alignment: merge NousResearch main {_SHA}(?: \(#\d+\))?$",
    rf"^Merge pull request #\d+ from [^/\s]+/(?:nous-sync/\d{{8}}-|house/reconcile-nous-){_SHA}$",
))
_QUEUE_REF = re.compile(r"(?:refs/heads/)?gh-readonly-queue/[^/]+/pr-(\d+)-[0-9a-f]{40}$")
WALK_LIMIT = 2000


class GitError(RuntimeError):
    pass


def git(cwd: str, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    res = subprocess.run(["git", *args], cwd=cwd, capture_output=True, check=False,
                         text=True, encoding="utf-8", errors="replace", timeout=300)
    if check and res.returncode != 0:
        raise GitError(f"git {' '.join(args)}: {(res.stderr or res.stdout).strip()[-400:]}")
    return res


def resolve(cwd: str, rev: str) -> str | None:
    res = git(cwd, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}", check=False)
    return (res.stdout.strip() or None) if res.returncode == 0 else None


def resolve_all(cwd: str, **revs: str) -> dict[str, str]:
    shas = {name: resolve(cwd, rev) for name, rev in revs.items()}
    missing = sorted(name for name, sha in shas.items() if not sha)
    if missing:
        raise GitError(f"cannot resolve {', '.join(missing)}: {revs}")
    return {name: sha for name, sha in shas.items() if sha}


def is_ancestor(cwd: str, older: str, newer: str) -> bool:
    res = git(cwd, "merge-base", "--is-ancestor", older, newer, check=False)
    if res.returncode not in (0, 1):
        raise GitError(f"merge-base --is-ancestor {older} {newer}: {res.stderr.strip()}")
    return res.returncode == 0


def merge_base(cwd: str, a: str, b: str) -> str | None:
    res = git(cwd, "merge-base", a, b, check=False)
    return (res.stdout.strip() or None) if res.returncode == 0 else None


def count(cwd: str, spec: str) -> int:
    return int(git(cwd, "rev-list", "--count", spec).stdout.strip())


@dataclass(frozen=True)
class Claim:
    commit: str
    subject: str
    upstream: str


def latest_claim(cwd: str, head: str, upstream: str, limit: int = WALK_LIMIT) -> Claim | None:
    """Newest first-parent commit whose subject names a NousResearch main commit it synced."""
    log = git(cwd, "log", "--first-parent", f"-n{limit}", "--format=%H%x00%s", head).stdout
    for line in log.splitlines():
        commit, _, subject = line.partition("\x00")
        match = next((m for m in (t.match(subject) for t in _SYNC_TITLES) if m), None)
        if not match:
            continue
        sha = resolve(cwd, match["sha"])
        if sha and is_ancestor(cwd, sha, upstream):
            return Claim(commit=commit, subject=subject, upstream=sha)
    return None


def check_main(cwd: str, head: str, upstream: str) -> tuple[bool, str]:
    shas = resolve_all(cwd, head=head, upstream=upstream)
    head_sha, up_sha = shas["head"], shas["upstream"]
    base = merge_base(cwd, head_sha, up_sha)
    behind = count(cwd, f"{head_sha}..{up_sha}")
    claim = latest_claim(cwd, head_sha, up_sha)
    facts = f"merge-base with NousResearch main: {base or 'none'}; behind by {behind} commits"
    if claim is None:
        return True, f"no Nous sync claim in the last {WALK_LIMIT} first-parent commits; {facts}"
    if is_ancestor(cwd, claim.upstream, head_sha):
        return True, (f"latest sync {claim.commit[:11]} ({claim.subject!r}) keeps NousResearch "
                      f"{claim.upstream[:11]} as an ancestor; {facts}")
    return False, (
        f"Nous ancestry lost: {claim.commit[:11]} ({claim.subject!r}) claims NousResearch main "
        f"{claim.upstream[:11]}, but that commit is not an ancestor of {head_sha[:11]} ({facts}). "
        "The sync PR was squashed or rebased. Repair with a tree-identical merge that records the "
        "upstream commit the PR head actually merged: U=$(git merge-base <PR head> upstream/main); "
        "git commit-tree HEAD^{tree} -p HEAD -p $U (== git merge -s ours $U); verify "
        "git diff --quiet HEAD <new>; land it as a MERGE-method queue entry (a squash of it is "
        "empty and repairs nothing)."
    )


def graph_proves_no_foreign_ancestry(cwd: str, base: str, queue: str, pr: str) -> str | None:
    """Why the entry is safe without NousResearch main, or None when it cannot be proven."""
    if is_ancestor(cwd, pr, queue):
        return "the queue commit contains the PR head, so no ancestry can be dropped"
    merges = git(cwd, "rev-list", "--merges", "--parents", f"{base}..{pr}").stdout.split("\n")
    for line in filter(None, merges):
        _, _, *others = line.split()
        if not all(is_ancestor(cwd, parent, base) for parent in others):
            return None
    return "every merge in the PR only merges fork main back in"


def check_queue(cwd: str, base: str, queue_head: str, pr_head: str, upstream: str,
                pr: str = "?") -> tuple[bool, str]:
    shas = resolve_all(cwd, base=base, queue=queue_head, pr=pr_head)
    up_sha = resolve(cwd, upstream)
    if up_sha is None:
        proof = graph_proves_no_foreign_ancestry(cwd, shas["base"], shas["queue"], shas["pr"])
        if proof:
            return True, f"NousResearch main unavailable; PR #{pr} is safe: {proof}"
        return False, (
            f"NousResearch main could not be fetched and PR #{pr} merges commits that are not on "
            "fork main, so the queue entry cannot be proven to keep upstream ancestry. Re-queue it."
        )
    shas["upstream"] = up_sha
    brought = merge_base(cwd, shas["pr"], shas["upstream"])
    if not brought or is_ancestor(cwd, brought, shas["base"]):
        return True, f"PR #{pr} brings no new NousResearch commits"
    new = count(cwd, f"{shas['base']}..{brought}")
    if is_ancestor(cwd, brought, shas["queue"]):
        return True, (f"PR #{pr} brings {new} NousResearch commits up to {brought[:11]}; "
                      "the queue commit keeps them as ancestors")
    parents = len(git(cwd, "rev-list", "--parents", "-n1", shas["queue"]).stdout.split()) - 1
    return False, (
        f"PR #{pr} brings {new} NousResearch commits up to {brought[:11]}, but the merge-queue "
        f"commit {shas['queue'][:11]} ({parents} parent{'s' if parents != 1 else ''}) does not "
        "contain them: the queue would squash or rebase a Nous sync and drop upstream ancestry. "
        "The queue merge method must be MERGE (ruleset 'main: pipeline gate', merge_queue."
        "merge_method). Re-queue after that; nothing has landed."
    )


def pr_number_from_ref(ref: str) -> str | None:
    match = _QUEUE_REF.search(ref or "")
    return match.group(1) if match else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--repo-dir", default=".")
    parser.add_argument("--upstream", default="refs/remotes/upstream/main")
    sub = parser.add_subparsers(dest="mode", required=True)
    m = sub.add_parser("main")
    m.add_argument("--head", default="HEAD")
    m.add_argument("--alert-only", action="store_true",
                   help="report a loss loudly but exit 0: text claims never gate a release")
    q = sub.add_parser("queue")
    q.add_argument("--base", required=True)
    q.add_argument("--queue-head", required=True)
    q.add_argument("--pr-head", required=True)
    q.add_argument("--pr", default="?")
    sub.add_parser("pr-number").add_argument("--ref", required=True)
    args = parser.parse_args(argv)
    if args.mode == "pr-number":
        number = pr_number_from_ref(args.ref)
        if not number:
            print(f"::error::not a merge-queue ref: {args.ref!r}")
            return 2
        print(number)
        return 0
    try:
        if args.mode == "main":
            ok, msg = check_main(args.repo_dir, args.head, args.upstream)
        else:
            ok, msg = check_queue(args.repo_dir, args.base, args.queue_head, args.pr_head,
                                  args.upstream, args.pr)
    except GitError as exc:
        print(f"::error title=Upstream ancestry guard::{exc}")
        return 0 if getattr(args, "alert_only", False) else 2
    print(json.dumps({"mode": args.mode, "ok": ok, "detail": msg}))
    print(("::notice title=Upstream ancestry::" if ok else "::error title=Upstream ancestry::") + msg)
    if not ok and (summary := os.environ.get("GITHUB_STEP_SUMMARY")):
        with open(summary, "a", encoding="utf-8") as out:
            out.write(f"## Nous upstream ancestry: ACTION NEEDED\n\n{msg}\n")
    return 0 if ok or getattr(args, "alert_only", False) else 1


if __name__ == "__main__":
    sys.exit(main())
