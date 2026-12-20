#!/usr/bin/env python3
"""Fork-only entry point for the contributor-email check (wraps ``check_contributor_emails.py``).

Nous's check stays byte-identical to Nous and decides what "mapped" means. This wrapper only
chooses which commits it reads: the PR's own first-parent commits. Commits that arrive through a
merge's second parent, such as a Nous upstream sync, were attributed upstream and are not this
PR's to map. The PR head comes from ``_HERMES_PR_HEAD_SHA`` because a PR checks out its merge ref.

Exit codes: Nous's (0 = every email mapped or no new commits, 1 = at least one unmapped email).
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from scripts.ci import check_contributor_emails as upstream

_AUDIT = "scripts/audit_pr_attribution.py"
_FORK_AUDIT = "scripts/fork_audit_pr_attribution.py"


def new_author_emails() -> list[str] | int:
    """Sorted unique author emails of the PR's own first-parent commits since the merge base with
    origin/main; git's exit code instead when there is no merge base (as Nous's function)."""
    tip = os.environ.get("_HERMES_PR_HEAD_SHA") or "HEAD"
    merge_base = upstream._git("merge-base", "origin/main", tip)
    if merge_base.returncode:
        return merge_base.returncode
    log = upstream._git("log", f"{merge_base.stdout.strip()}..{tip}", "--format=%ae", "--no-merges",
                        "--first-parent").stdout
    emails = sorted(set(log.splitlines()))
    return emails if "".join(emails) else []


def main() -> int:
    vars(upstream).update(new_author_emails=new_author_emails,
                          HOW_TO_FIX=upstream.HOW_TO_FIX.replace(_AUDIT, _FORK_AUDIT))
    status = upstream.main()
    if status == 1:
        print(f"\nOn this fork run `python3 {_FORK_AUDIT} --fix`: it reads the same commits as this check.")
    return status


if __name__ == "__main__":
    sys.exit(main())
