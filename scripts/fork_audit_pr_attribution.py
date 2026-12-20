#!/usr/bin/env python3
"""Fork-only entry point for ``scripts/audit_pr_attribution.py`` (same arguments).

    python3 scripts/fork_audit_pr_attribution.py            # report only
    python3 scripts/fork_audit_pr_attribution.py --fix      # create mapping files

Nous's audit stays byte-identical to Nous. This wrapper only chooses which commits it reads, the
same ones as the fork's CI check (``scripts/ci/fork_check_contributor_emails.py``): the branch's
own first-parent commits. Commits merged in from upstream were attributed there.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import audit_pr_attribution as upstream


def new_emails() -> list[str]:
    base = upstream.run("git", "merge-base", "origin/main", "HEAD")
    log = upstream.run("git", "log", f"{base}..HEAD", "--format=%ae", "--no-merges", "--first-parent",
                       check=False)
    return sorted({e for e in log.splitlines() if e.strip()})


def main() -> int:
    vars(upstream).update(new_emails=new_emails)
    return upstream.main()


if __name__ == "__main__":
    sys.exit(main())
