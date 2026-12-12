#!/usr/bin/env python3
"""Fork-only: flag install-hook files in a PR, waived by the ``ci-reviewed`` label.

Root install hooks (setup.py, sitecustomize.py, ...) run before Hermes starts. Runs right after
``scan_supply_chain.py patterns`` in the same workflow step and folds its finding into that
step's report file and ``found`` output, so the review_status plumbing is unchanged.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

INSTALL_HOOK_FILES = re.compile(r"^(setup\.py|setup\.cfg|sitecustomize\.py|usercustomize\.py|__init__\.pth)$")
REPORT_NAME = "supply-chain-findings.md"


def install_hook_findings() -> str:
    """House: root install hooks run before Hermes starts; the fork's ``ci-reviewed`` label waives them."""
    if os.environ.get("CI_REVIEWED") == "true":
        return ""
    commits = f"{os.environ['_HERMES_PR_BASE_SHA']}...{os.environ['_HERMES_PR_HEAD_SHA']}"
    result = subprocess.run(("git", "diff", "--diff-filter=d", "--name-only", commits), stdout=subprocess.PIPE,
                            stdin=subprocess.DEVNULL, timeout=300, check=False)
    names = result.stdout.decode("utf-8", "surrogateescape").split("\n")
    hits = [n for n in names if INSTALL_HOOK_FILES.match(n)]
    if not hits:
        return ""
    return ("\n### 🚨 CRITICAL: Install-hook file added or modified\n"
            "These files can execute code during package installation or interpreter startup.\n\n"
            "**Files:**\n```\n" + "\n".join(hits) + "\n```\n")


def main() -> int:
    hooks = install_hook_findings()
    if not hooks:
        return 0
    report = Path(os.environ["RUNNER_TEMP"], REPORT_NAME)
    # scan_supply_chain.py wrote ``findings + "\n"`` when it found anything; keep that framing.
    existing = report.read_text(encoding="utf-8-sig", errors="surrogateescape")[:-1] if report.exists() else ""
    report.write_text(existing + hooks + "\n", encoding="utf-8", errors="surrogateescape")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as fh:
        fh.write("found=true\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
