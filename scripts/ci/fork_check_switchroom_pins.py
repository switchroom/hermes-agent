#!/usr/bin/env python3
"""Fork-only: every Switchroom action this repository's workflows pin is on Switchroom main.

The Agent release workflows run Switchroom's release scripts and actions as
``uses: switchroom/switchroom/.github/actions/<name>@<40-hex sha>``. That commit's bytes are
what gate, publish and pin every Agent image, so it must be a reviewed commit on
``switchroom/switchroom`` main, never the head of an open pull request there (a squash merge
leaves that head off main for good). For each distinct pinned commit this asks GitHub's
compare API for ``main...<sha>`` and passes only ``identical`` (main's tip) or ``behind``
(an ancestor of main). Anything else, or an unreadable answer, fails.

    python3 scripts/ci/fork_check_switchroom_pins.py            # .github/workflows/*.yml
    GH_TOKEN=... python3 scripts/ci/fork_check_switchroom_pins.py

Reads only public data of the Switchroom repository; writes nothing.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.ci.fork_release_handoff_select import gh_api

SWITCHROOM = "switchroom/switchroom"
USES_RE = re.compile(r"(?m)^\s*-?\s*uses:\s*switchroom/switchroom/(\.github/actions/[^@\s]+)@([^\s#]+)")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
ON_MAIN = {"identical", "behind"}

Api = Callable[[str], Any]


def pinned(workflows: Path) -> dict[str, list[str]]:
    """Pinned commit -> the ``file: action`` uses that name it."""
    pins: dict[str, list[str]] = {}
    for path in sorted([*workflows.glob("*.yml"), *workflows.glob("*.yaml")]):
        for action, ref in USES_RE.findall(path.read_text(encoding="utf-8-sig")):
            pins.setdefault(ref, []).append(f"{path.name}: {action}")
    return pins


def problems(pins: dict[str, list[str]], api: Api) -> list[str]:
    found = []
    for ref, uses in sorted(pins.items()):
        where = ", ".join(uses)
        if not SHA_RE.match(ref):
            found.append(f"{ref} ({where}) is not a 40-hex commit")
            continue
        try:
            payload = api(f"repos/{SWITCHROOM}/compare/main...{ref}?per_page=1")
        except RuntimeError as exc:
            found.append(f"{ref} ({where}): cannot compare with {SWITCHROOM} main: {str(exc).strip()[:200]}")
            continue
        status = payload.get("status") if isinstance(payload, dict) else None
        if status not in ON_MAIN:
            found.append(f"{ref} ({where}) is not on {SWITCHROOM} main (compare main...{ref[:12]}: {status!r}); "
                         "pin the merged commit on main, not a pull request head")
    return found


def main(argv: list[str] | None = None, api: Api = gh_api, workflows: Path = ROOT / ".github/workflows") -> int:
    del argv
    pins = pinned(workflows)
    found = problems(pins, api)
    for line in found:
        print(f"::error title=Switchroom pin::{line}", file=sys.stderr, flush=True)
    if not found:
        print(f"{len(pins)} pinned Switchroom commit(s), all on {SWITCHROOM} main")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
