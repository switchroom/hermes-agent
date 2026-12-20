#!/usr/bin/env python3
"""Fork-only guard: AGENTS.md is the single instruction file in every directory.

Switchroom rule: next to every tracked ``AGENTS.md``, ``CLAUDE.md`` and ``AGENT.md`` are relative
symlinks whose target is exactly ``AGENTS.md`` (git mode 120000), so Claude Code, Codex and Hermes
read one file and the copies cannot drift or be reverted into regular files. Fails when:

* a ``CLAUDE.md`` or ``AGENT.md`` is not a symlink (git mode other than 120000);
* a symlink points anywhere but ``AGENTS.md``;
* a ``CLAUDE.md`` or ``AGENT.md`` has no sibling ``AGENTS.md`` (orphan);
* an ``AGENTS.md`` is missing either symlink;
* any other instruction file is tracked (``SWITCHROOM.md``, ``GEMINI.md``, ``.cursorrules``,
  ``AGENTS.override.md``, ``copilot-instructions.md``), or ``AGENTS.md`` / ``AGENT.md`` appears in
  a different letter case.

Runs unconditionally in fork-repo-guards.yml (Markdown-only changes skip the Python lane, which is
exactly the change that breaks this). Local: ``python scripts/ci/check_instruction_files.py``.
Fork-only file; Nous has no equivalent, so it never conflicts in a sync.

Exit codes: 0 = clean, 1 = violations (printed), 2 = git error.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path, PurePosixPath

CANONICAL = "AGENTS.md"
LINKS = ("CLAUDE.md", "AGENT.md")
FORBIDDEN = {
    "SWITCHROOM.md", "GEMINI.md", ".cursorrules", "AGENTS.override.md", "copilot-instructions.md",
}
SYMLINK_MODE = "120000"


def tracked(repo: Path) -> list[tuple[str, str, str]]:
    """``(mode, path, blob)`` for every index entry."""
    out = subprocess.run(
        ["git", "ls-files", "-s", "-z"], cwd=repo, capture_output=True, check=True,
        stdin=subprocess.DEVNULL, timeout=120,
    ).stdout.decode("utf-8", "surrogateescape")
    rows = []
    for rec in filter(None, out.split("\0")):
        meta, _, path = rec.partition("\t")
        mode, blob, _stage = meta.split()
        rows.append((mode, path, blob))
    return rows


def _target(repo: Path, blob: str) -> str:
    return subprocess.run(
        ["git", "cat-file", "blob", blob], cwd=repo, capture_output=True, check=True,
        stdin=subprocess.DEVNULL, timeout=60,
    ).stdout.decode("utf-8", "surrogateescape")


def violations(repo: Path) -> list[str]:
    rows = tracked(repo)
    by_path = {path: (mode, blob) for mode, path, blob in rows}
    problems: list[str] = []
    for mode, path, blob in rows:
        p = PurePosixPath(path)
        name, parent = p.name, p.parent
        sibling = str(parent / CANONICAL)
        if name in FORBIDDEN:
            problems.append(f"{path}: instruction file not allowed; fold it into {sibling}")
        elif name.casefold() in {CANONICAL.casefold(), "agent.md"} and name not in (CANONICAL, "AGENT.md"):
            problems.append(f"{path}: wrong letter case; the names are AGENTS.md and AGENT.md")
        if name in LINKS:
            if mode != SYMLINK_MODE:
                problems.append(f"{path}: must be a symlink to {CANONICAL} (git mode 120000), is mode {mode}")
            elif (target := _target(repo, blob)) != CANONICAL:
                problems.append(f"{path}: symlink target is {target!r}, must be exactly {CANONICAL!r}")
            if sibling not in by_path:
                problems.append(f"{path}: orphan, no {sibling} beside it")
        if name == CANONICAL:
            if mode == SYMLINK_MODE:
                problems.append(f"{path}: AGENTS.md is the real file and must not be a symlink")
            for link in LINKS:
                if str(parent / link) not in by_path:
                    problems.append(f"{path}: missing {parent / link} (symlink to {CANONICAL})")
    return sorted(set(problems))


def main(repo: Path) -> int:
    try:
        found = violations(repo)
    except (subprocess.SubprocessError, OSError) as exc:
        print(f"check_instruction_files: git failed: {exc}", file=sys.stderr)
        return 2
    for line in found:
        print(f"::error::{line}")
    if found:
        print(
            "Fix: keep one AGENTS.md per directory; `ln -s AGENTS.md CLAUDE.md && ln -s AGENTS.md AGENT.md` "
            "beside it. Edit AGENTS.md only.",
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(__file__).resolve().parents[2]))
