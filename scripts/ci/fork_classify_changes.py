#!/usr/bin/env python3
"""Fork-only entry point for the change classifier (wraps ``scripts/ci/classify_changes.py``).

The fork's detect action runs this file. Nous's classifier decides every Nous lane and stays
byte-identical to Nous; this file adds the lanes only the fork reads and applies the fork's
image policy on top:

``mcp_catalog`` / ``ci_review``  review gates (``scripts/ci/fork_review_files.py``)

    printf '%s\\n' "$CHANGED" | python3 -m scripts.ci.fork_classify_changes

Every other name (``changed_paths``, ``_SHARED_HUBS``, ...) resolves to Nous's module, so code
that needs the classifier's tables can import this module in its place.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from hermes_agent.compat.paths import original_path
from scripts.ci import classify_changes as upstream
from scripts.ci.ci_policy import apply_fork_classification, is_agent_instruction, is_fork
from scripts.ci.fork_review_files import ci_review_files, review_lanes

def __getattr__(name: str):
    """Anything this file does not define is Nous's (module ``__getattr__``, PEP 562)."""
    return getattr(upstream, name)


def _runs_every_lane(files: list[str]) -> bool:
    """Nous's fail-open rule: no diff, or a CI definition changed, turns every lane on."""
    return not files or any(f.startswith(".github/") or f in upstream._CI_CONFIG_FILES for f in files)


def classify(files: list[str], run_e2e: bool = False, *, fork: bool = False) -> dict[str, bool]:
    """Nous's lanes for ``files`` plus the fork's lanes.

    ``run_e2e`` is the pull request's ``run-e2e`` label. ``fork`` applies the maintained fork's
    narrower image policy.
    """
    lanes = upstream.classify(files, run_e2e)
    files = [original_path(f.strip()) for f in files if f.strip()]
    if fork and any(is_agent_instruction(Path(f)) for f in files):
        lanes["python"] = True
    lanes.update(review_lanes(files))
    if _runs_every_lane(files):
        # mcp_catalog stays path-gated: it is not needed unless those files are modified.
        lanes["ci_review"] = True
    return apply_fork_classification(files, lanes) if fork else lanes


def main() -> int:
    lines = sys.stdin.read().splitlines()
    if not is_fork() and not any(f.strip() for f in lines):
        recovered = upstream.pull_request_changed_files()
        if recovered:
            print(
                f"compare API returned no files; recovered {len(recovered)} "
                "path(s) from the pull request files endpoint",
                file=sys.stderr,
            )
            lines = recovered
    files = upstream.changed_paths(lines)
    lanes = classify(files, run_e2e=upstream.RUN_E2E_LABEL in upstream.pull_request_labels(),
                     fork=is_fork())
    out = "\n".join([
        *(f"{key}={str(value).lower()}" for key, value in lanes.items()),
        f"ci_review_files={json.dumps(ci_review_files(files))}",
    ])
    if dest := os.environ.get("GITHUB_OUTPUT"):
        with open(dest, "a", encoding="utf-8") as fh:
            fh.write(out + "\n")
    print(out)  # echo for local runs + CI step logs
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
