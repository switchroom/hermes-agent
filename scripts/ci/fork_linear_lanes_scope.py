#!/usr/bin/env python3
"""Fork-only: does a change reach the Core that switchroom's Linear plugin runs on?

``.github/workflows/fork-linear-lanes.yml`` runs switchroom/switchroom's real-Agent Linear legs
against a PR's own Core checkout. This decides, from the changed paths alone, whether a PR or
merge-queue entry runs them. Any doubt runs: an unknown diff, an unknown top-level directory, or a
dispatch.

The scope is the import closure of the public Linear lanes, not a guess. ``derive`` walks every
import (module level, function local, relative, ``importlib.import_module("...")`` and dotted
string literals such as ``mock.patch`` targets) from the files those lanes load (public
``plugins/``, the Linear scenario tests and their fixtures, ``test_claude_acp_context.py``,
``test_plugin_core_imports.py``, ``scripts/run-linear-*.py``) through this tree. On 21 Dec 2026 it
reached 3,075 of the 3,163 Core runtime Python files, in every top-level Python package except
``evals`` and ``tests``. Much of the rest is loaded dynamically (``persistence/sqlite`` through
``persistence_assembly``), so the scope is those packages whole, not a file list. Under
``plugins/`` only the parts Core imports are in scope; bundled platform adapters are not.
``derive`` prints any closure file this scope would skip (none today).

Usage:
  fork_linear_lanes_scope.py scope --event pull_request --base SHA --head SHA  (prints run=true|false)
  fork_linear_lanes_scope.py derive --switchroom PATH [--agent .]               (exit 1 on drift)
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

WORKFLOW = ".github/workflows/fork-linear-lanes.yml"
# Changing any of these changes what the workflow proves, so it always runs.
SELF = frozenset({WORKFLOW, "scripts/ci/fork_linear_lanes_scope.py", "tests/ci/test_fork_linear_lanes_scope.py"})
# Top-level Python packages the lanes import (derive). pm/ also builds the journey proof's env.
CORE_PACKAGES = frozenset({
    "acp_adapter", "agent", "approval", "bots", "browser", "cron", "gateway", "hermes_agent",
    "hermes_cli", "hermes_platform", "hermes_secret_port", "persistence", "pm", "providers",
    "session_rules", "speech", "terminal_backends", "tools", "tui_gateway", "utils",
})
# Runtime data Core reads: agent.i18n loads the bundled catalogs.
CORE_DATA_DIRS = frozenset({"locales"})
# The resolved dependency set of every leg's Agent environment.
CORE_FILES = frozenset({"pyproject.toml", "uv.lock"})
# Bundled plugins: only the plugin system itself and the parts Core imports.
PLUGIN_PREFIXES = (
    "plugins/__init__.py", "plugins/plugin_loader.py", "plugins/plugin_storage.py", "plugins/plugin_utils.py",
    "plugins/computer_use/", "plugins/config_backends/", "plugins/context_engine/", "plugins/cron_providers/",
    "plugins/memory/", "plugins/secret_store/", "plugins/web/",
)
# Top-level directories the lanes never load: a change only here skips them.
NON_RUNTIME_DIRS = frozenset({
    ".github", "apps", "assets", "contributors", "docker", "docs", "evals", "nix", "optional-skills",
    "plugin-catalog", "plugins", "scripts", "skills", "tests", "tests-js", "ui-tui", "web", "website",
})
SHA = re.compile(r"[0-9a-f]{40}")
DOTTED = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+")
SCOPED_EVENTS = frozenset({"pull_request", "merge_group"})


@dataclass(frozen=True)
class Decision:
    run: bool
    why: str


def in_scope(path: str) -> bool | None:
    """True: the lanes load it. False: they never do. None: unknown, so it runs."""
    if path in SELF or path in CORE_FILES or path.startswith(PLUGIN_PREFIXES):
        return True
    top, sep, _ = path.partition("/")
    if not sep:
        return path.endswith(".py")  # Root modules (run_agent.py, model_tools.py, ...) are Core.
    if top in CORE_PACKAGES or top in CORE_DATA_DIRS:
        return True
    return False if top in NON_RUNTIME_DIRS else None


def decide(event: str, paths: list[str] | None) -> Decision:
    if event not in SCOPED_EVENTS:
        return Decision(True, f"{event}: always runs")
    if not paths:
        return Decision(True, "changed paths unknown: runs")
    hits = [p for p in paths if in_scope(p)]
    if hits:
        return Decision(True, f"{len(hits)} Linear-lane Core path(s), e.g. {hits[:5]}")
    unknown = [p for p in paths if in_scope(p) is None]
    if unknown:
        return Decision(True, f"path(s) outside the known tree layout, e.g. {unknown[:5]}: runs")
    return Decision(False, f"none of {len(paths)} changed path(s) reaches the Core the Linear lanes load")


def changed_paths(repo: Path, base: str, head: str) -> list[str] | None:
    if not SHA.fullmatch(base or "") or not head:
        return None
    try:
        raw = subprocess.run(
            ["git", "-C", str(repo), "diff", "--name-only", "-z", "--no-renames", base, head, "--"],
            capture_output=True, check=True, timeout=120,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    return [p for p in raw.decode("utf-8", "replace").split("\0") if p]


# ── derive: the import closure behind the scope ──────────────────────────────────────────────


def _relative_base(package: str | None, level: int) -> list[str] | None:
    if package is None:
        return None
    parts = package.split(".") if package else []
    return parts[: len(parts) - (level - 1)] if level <= len(parts) + 1 else None


def _import_from(node: ast.ImportFrom, package: str | None) -> list[str]:
    if node.level:
        base = _relative_base(package, node.level)
        if base is None:
            return []
        module = ".".join(base + ([node.module] if node.module else []))
    else:
        module = node.module or ""
    return [module, *(f"{module}.{alias.name}" for alias in node.names)]


def imported_names(source: bytes, package: str | None, roots: frozenset[str]) -> list[str]:
    """Every dotted module name the source can import; ``package`` resolves relative imports."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            names.extend(_import_from(node, package))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and DOTTED.fullmatch(node.value):
            if node.value.split(".", 1)[0] in roots:
                names.append(node.value)
    return names


def module_files(agent: Path, dotted: str) -> list[Path]:
    """The files importing ``dotted`` executes: each package ``__init__`` on the way, then the module."""
    parts = dotted.split(".")
    found: list[Path] = []
    for depth in range(1, len(parts) + 1):
        base = agent.joinpath(*parts[:depth])
        if (base / "__init__.py").is_file():
            found.append(base / "__init__.py")
        elif base.with_suffix(".py").is_file():
            found.append(base.with_suffix(".py"))
            break
        else:
            break
    return found


def _package_of(agent: Path, path: Path) -> str:
    parts = list(path.relative_to(agent).with_suffix("").parts)
    return ".".join(parts[:-1])


def lane_seeds(switchroom: Path) -> list[Path]:
    tests = switchroom / "tests"
    named = {"test_claude_acp_context.py", "test_plugin_core_imports.py"}
    return sorted([
        *(switchroom / "plugins").rglob("*.py"),
        *(p for p in tests.glob("*.py") if p.name.startswith(("test_linear_", "linear_")) or p.name in named),
        *(switchroom / "scripts").glob("run-linear-*.py"),
    ])


def closure(agent: Path, seeds: list[Path]) -> set[str]:
    roots = frozenset(p.name for p in agent.iterdir() if (p / "__init__.py").is_file()) | frozenset(
        p.stem for p in agent.glob("*.py"))
    seen: set[Path] = set()
    todo = [(seed, None) for seed in seeds]
    while todo:
        path, package = todo.pop()
        for name in imported_names(path.read_bytes(), package, roots):
            if name.split(".", 1)[0] not in roots:
                continue
            for found in module_files(agent, name):
                if found not in seen:
                    seen.add(found)
                    todo.append((found, _package_of(agent, found)))
    return {path.relative_to(agent).as_posix() for path in seen}


def derive(agent: Path, switchroom: Path) -> int:
    reached = closure(agent.resolve(), lane_seeds(switchroom.resolve()))
    by_top = Counter(path.split("/", 1)[0] if "/" in path else "<root module>" for path in reached)
    print(f"Linear lane import closure: {len(reached)} files")
    for top, count in sorted(by_top.items()):
        print(f"  {top}: {count}")
    missed = sorted(path for path in reached if in_scope(path) is not True)
    for path in missed:
        print(f"::warning title=Linear lane scope drift::{path} is imported by the Linear lanes but out of scope")
    return 1 if missed else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    scope = sub.add_parser("scope", help="print run=true|false for a GitHub output")
    scope.add_argument("--event", required=True)
    scope.add_argument("--base", default="")
    scope.add_argument("--head", default="HEAD")
    scope.add_argument("--repo", type=Path, default=Path("."))
    scope.add_argument("--files", nargs="*", help="explicit changed paths instead of a git diff")
    drv = sub.add_parser("derive", help="recompute the import closure from a switchroom checkout")
    drv.add_argument("--switchroom", type=Path, required=True)
    drv.add_argument("--agent", type=Path, default=Path("."))
    args = parser.parse_args(argv)
    if args.command == "derive":
        return derive(args.agent, args.switchroom)
    paths = args.files if args.files is not None else changed_paths(args.repo, args.base, args.head)
    decision = decide(args.event, paths)
    print(f"Linear lanes: run={str(decision.run).lower()} ({decision.why})", file=sys.stderr)
    print(f"run={str(decision.run).lower()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
