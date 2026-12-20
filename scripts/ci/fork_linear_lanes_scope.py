#!/usr/bin/env python3
"""Fork-only: does a change reach the Core that switchroom's Linear plugin runs on?

``.github/workflows/fork-linear-lanes.yml`` runs switchroom/switchroom's real-Agent Linear legs
against a PR's own Core checkout. This decides, from the changed paths alone, whether a PR or
merge-queue entry runs them. Any doubt runs: an unknown diff, an unknown top-level directory, or a
dispatch.

The scope is the import closure of the public Linear lanes, not a guess. ``derive`` walks every
import (module level, function local, relative, through namespace packages,
``importlib.import_module("...")`` and dotted string literals such as ``mock.patch`` targets) from
the files those lanes load (public ``plugins/``, the Linear scenario tests and their fixtures,
``test_claude_acp_context.py``, ``test_plugin_core_imports.py``, ``scripts/run-linear-*.py``)
through this tree. A directory of this tree that a lane puts on ``sys.path`` as a literal path
(``source / "tests" / "gateway" / "fixtures"``) is searched too. It reaches nearly every Core
runtime Python file, in every top-level Python package except ``evals``. Much of the rest is
loaded dynamically (``persistence/sqlite`` through ``persistence_assembly``, bundled plugins
through the plugin loader), so the scope is those packages whole, all of ``plugins/``, and the
parts of ``tests/`` the native journey proof imports from this checkout. ``derive`` prints any
closure file this scope would skip. It cannot see a file a lane only runs as a subprocess or
reads as data; those sit inside the whole directories above.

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
# Top-level Python packages the lanes import (derive), whole. pm/ also builds the journey proof's
# env; plugins/ holds the bundled plugins Core imports and loads (platforms, model providers,
# delegation, browser, image generation, ...).
CORE_PACKAGES = frozenset({
    "acp_adapter", "agent", "approval", "bots", "browser", "cron", "gateway", "hermes_agent",
    "hermes_cli", "hermes_platform", "hermes_secret_port", "persistence", "plugins", "pm", "providers",
    "session_rules", "speech", "terminal_backends", "tools", "tui_gateway", "utils",
})
# Runtime data Core reads: agent.i18n loads the bundled catalogs.
CORE_DATA_DIRS = frozenset({"locales"})
# The resolved dependency set of every leg's Agent environment.
CORE_FILES = frozenset({"pyproject.toml", "uv.lock"})
# This checkout's tests the native journey proof imports: it puts tests/gateway/fixtures on
# sys.path, and local_recovery_probe imports tests.gateway, tests.waiting and tests.fixtures (and
# spawns a daemon script from that fixtures directory).
AGENT_TEST_PREFIXES = ("tests/__init__.py", "tests/waiting.py", "tests/gateway/", "tests/fixtures/")
# Release scripts Core imports from a source checkout (function-local, e.g. hermes_cli.release_channels
# -> scripts.releases.versioning); scripts/ is a namespace package.
CORE_SCRIPT_PREFIXES = ("scripts/build/", "scripts/bundles/", "scripts/releases/", "scripts/termux/")
# Top-level directories the lanes never load: a change only here skips them.
NON_RUNTIME_DIRS = frozenset({
    ".github", "apps", "assets", "contributors", "docker", "docs", "evals", "nix", "optional-skills",
    "plugin-catalog", "scripts", "skills", "tests", "tests-js", "ui-tui", "web", "website",
})
# Root files the lanes never read: prose and front-end, editor, image and repository tooling.
# Any other root file that is not Python is unknown, so it runs.
NON_RUNTIME_ROOT_FILES = frozenset({
    ".coderabbit.yaml", ".dockerignore", ".env.example", ".envrc", ".gitattributes", ".gitignore",
    ".hadolint.yaml", ".mailmap", ".npmrc", ".nvmrc", ".oxfmtrc.json", "Dockerfile", "LICENSE",
    "activate", "activate.fish", "activate.ps1", "cli-config.yaml.example", "docker-compose.windows.yml",
    "docker-compose.yml", "flake.lock", "flake.nix", "justfile", "lefthook.yml", "oxlint.config.shared.mts",
    "package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml", "ruff.toml", "setup-hermes.ps1", "setup-hermes.sh",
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
    if path in SELF or path in CORE_FILES or path.startswith(AGENT_TEST_PREFIXES + CORE_SCRIPT_PREFIXES):
        return True
    top, sep, _ = path.partition("/")
    if not sep:
        return _root_file(path)
    if top in CORE_PACKAGES or top in CORE_DATA_DIRS:
        return True
    return False if top in NON_RUNTIME_DIRS else None


def _root_file(name: str) -> bool | None:
    if name.endswith(".py"):
        return True  # Root modules (run_agent.py, model_tools.py, ...) are Core.
    if name in NON_RUNTIME_ROOT_FILES or name.endswith(".md") or name.startswith("README"):
        return False
    return None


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


@dataclass(frozen=True)
class Imports:
    names: list[str]
    # Literal path parts a file puts on sys.path (``source / "tests" / "gateway" / "fixtures"``).
    sys_paths: list[tuple[str, ...]]


def _path_literal(node: ast.AST) -> tuple[str, ...]:
    """The string parts of a ``base / "a" / "b"`` chain, under any ``str(...)`` wrapper."""
    if isinstance(node, ast.Call) and len(node.args) == 1:
        return _path_literal(node.args[0])
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        right = node.right.value if isinstance(node.right, ast.Constant) and isinstance(node.right.value, str) else None
        return (*_path_literal(node.left), right) if right else ()
    return ()


def _sys_path_entry(node: ast.Call) -> tuple[str, ...]:
    func = node.func
    if (isinstance(func, ast.Attribute) and func.attr in ("insert", "append")
            and isinstance(func.value, ast.Attribute) and func.value.attr == "path"
            and isinstance(func.value.value, ast.Name) and func.value.value.id == "sys" and node.args):
        return _path_literal(node.args[-1])
    return ()


def imported_names(source: bytes, package: str | None, roots: frozenset[str]) -> Imports:
    """Every dotted module name the source can import; ``package`` resolves relative imports."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return Imports([], [])
    found = Imports([], [])
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            found.names.extend(_import_from(node, package))
        elif isinstance(node, ast.Call) and (parts := _sys_path_entry(node)):
            found.sys_paths.append(parts)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and DOTTED.fullmatch(node.value):
            if node.value.split(".", 1)[0] in roots:
                found.names.append(node.value)
    return found


def module_files(root: Path, dotted: str) -> list[Path]:
    """The files importing ``dotted`` from ``root`` executes: each package ``__init__`` on the way
    (namespace packages have none and are walked through), then the module."""
    parts = dotted.split(".")
    found: list[Path] = []
    for depth in range(1, len(parts) + 1):
        base = root.joinpath(*parts[:depth])
        if (base / "__init__.py").is_file():
            found.append(base / "__init__.py")
        elif base.with_suffix(".py").is_file():
            found.append(base.with_suffix(".py"))
            break
        elif not base.is_dir():
            break
    return found


def _package_of(root: Path, path: Path) -> str:
    parts = list(path.relative_to(root).with_suffix("").parts)
    return ".".join(parts[:-1])


def lane_seeds(switchroom: Path) -> list[Path]:
    tests = switchroom / "tests"
    named = {"test_claude_acp_context.py", "test_plugin_core_imports.py"}
    return sorted([
        # Plugin sources as test_plugin_core_imports.py reads them: without the plugins' own tests.
        *(p for p in (switchroom / "plugins").rglob("*.py") if "tests" not in p.relative_to(switchroom).parts),
        *(p for p in tests.glob("*.py") if p.name.startswith(("test_linear_", "linear_")) or p.name in named),
        *(switchroom / "scripts").glob("run-linear-*.py"),
    ])


def _top_names(root: Path) -> frozenset[str]:
    return frozenset(p.name for p in root.iterdir() if p.is_dir()) | frozenset(p.stem for p in root.glob("*.py"))


class _Walk:
    """Import search over this tree plus the tree directories the lanes put on sys.path."""

    def __init__(self, agent: Path, switchroom: Path):
        self.agent, self.switchroom = agent, switchroom
        self.roots: dict[Path, frozenset[str]] = {agent: _top_names(agent)}
        self.seen: set[Path] = set()
        self.todo: list[tuple[Path, Path | None]] = []

    def names(self) -> frozenset[str]:
        return frozenset().union(*self.roots.values())

    def add_sys_path(self, parts: tuple[str, ...]) -> None:
        # A literal path names no base, so only one that exists here and not in switchroom's own tree
        # (``ROOT / "tests"`` is switchroom's) is taken as this tree's.
        extra = self.agent.joinpath(*parts)
        if self.switchroom.joinpath(*parts).exists() or not extra.is_dir() or extra in self.roots:
            return
        if extra.resolve().is_relative_to(self.agent):
            self.roots[extra] = _top_names(extra)

    def visit(self, path: Path, root: Path | None) -> None:
        found = imported_names(path.read_bytes(), _package_of(root, path) if root else None, self.names())
        for parts in found.sys_paths:
            self.add_sys_path(parts)
        for name in found.names:
            top = name.split(".", 1)[0]
            for search, tops in list(self.roots.items()):
                if top not in tops:
                    continue
                for file in module_files(search, name):
                    if file not in self.seen:
                        self.seen.add(file)
                        self.todo.append((file, search))


def closure(agent: Path, switchroom: Path) -> set[str]:
    walk = _Walk(agent, switchroom)
    seeds = lane_seeds(switchroom)
    for seed in seeds:  # Seeds first: their sys.path entries widen the search for everything after.
        walk.visit(seed, None)
    while walk.todo:
        walk.visit(*walk.todo.pop())
    return {path.relative_to(agent).as_posix() for path in walk.seen}


def derive(agent: Path, switchroom: Path) -> int:
    reached = closure(agent.resolve(), switchroom.resolve())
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
