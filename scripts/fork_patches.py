#!/usr/bin/env python3
"""Fork-only: the register of Nous product files this fork edits, checked against the diff.

``docs/fork-patches.json`` holds one entry per reason: what the edit does, when it can
go, and the files that carry it. The set of edited files is never typed in by hand; it is
read from git, with the same definition the edit-count guard uses.

    python3 scripts/fork_patches.py           # the register, with line counts from the diff
    python3 scripts/fork_patches.py --check   # exit 1 if the register and the diff differ

Needs Nous main locally: ``git fetch upstream main``.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from scripts.ci.fork_nous_edit_ratchet import edited_nous_files, git, merge_base

REGISTER = ROOT / "docs/fork-patches.json"
FIELDS = ("id", "reason", "exit", "paths")


def problems(entries: list[dict], edited: set[str]) -> list[str]:
    """Every way the register and the edited files disagree."""
    found, seen, ids = [], {}, set()
    for entry in entries:
        name = entry.get("id") or "<no id>"
        if missing := [field for field in FIELDS if not entry.get(field)]:
            found.append(f"{name}: empty {', '.join(missing)}")
        if name in ids:
            found.append(f"{name}: id used twice")
        ids.add(name)
        for path in entry.get("paths", []):
            if path in seen:
                found.append(f"{path}: listed in both {seen[path]} and {name}")
            seen[path] = name
    found += [f"{path}: edited, but in no entry" for path in sorted(edited - set(seen))]
    found += [f"{path}: listed in {seen[path]}, but not edited any more" for path in sorted(set(seen) - edited)]
    return found


def line_counts(base: str, head: str) -> dict[str, tuple[int, int]]:
    counts = {}
    for row in git("diff", "--no-renames", "--numstat", base, head).splitlines():
        added, removed, path = row.split("\t", 2)
        counts[path] = (int(added) if added.isdigit() else 0, int(removed) if removed.isdigit() else 0)
    return counts


def render(entries: list[dict], counts: dict[str, tuple[int, int]]) -> str:
    rows = ["| Patch | Files | Lines +/- | Why | Goes when |", "| --- | --- | --- | --- | --- |"]
    for entry in entries:
        added = sum(counts.get(path, (0, 0))[0] for path in entry["paths"])
        removed = sum(counts.get(path, (0, 0))[1] for path in entry["paths"])
        rows.append(f"| {entry['id']} | {len(entry['paths'])} | +{added} -{removed} | {entry['reason']} | {entry['exit']} |")
    return "\n".join(rows)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--head", default="HEAD")
    parser.add_argument("--upstream", default="refs/remotes/upstream/main")
    args = parser.parse_args(argv)
    entries = json.loads(REGISTER.read_text(encoding="utf-8-sig"))["patches"]
    base = merge_base(args.head, args.upstream)
    edited = edited_nous_files(args.head, base)
    found = problems(entries, edited)
    if args.check:
        for line in found:
            print(line)
        print(f"{len(edited)} edited Nous product files, {len(entries)} entries, "
              f"{len(found)} problems (merge base {base[:12]})")
    else:
        print(render(entries, line_counts(base, args.head)))
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
