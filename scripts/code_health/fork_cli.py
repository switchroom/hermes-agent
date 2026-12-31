"""Fork-only entry point for the code-health ratchet (wraps ``scripts/code_health/cli.py``).

    python -m scripts.code_health.fork_cli [--inherited-upstream REF] <Nous's own arguments>

Nous's engine judges the change and stays byte-identical to Nous. This file adds the two things
only the fork needs, by standing in for three names ``cli.run`` looks up while it runs:

* **Trusted parents.** ``--inherited-upstream REF`` trusts the merge-base of ``REF`` (Nous's tip)
  and the base as a second comparison parent, so content byte-identical to Nous is not growth
  over the trimmed fork. A finding survives only when every trusted parent also reports it.
* **The fork allow-list** (``scripts/code_health/fork_allow.py``), applied after Nous's in-file
  allows.

A name that is missing from Nous's ``cli`` fails the run: a ratchet that silently dropped the
fork rules would report the wrong verdict in either direction.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from types import ModuleType

from scripts.code_health import cli, gitio
from scripts.code_health.config import in_scope
from scripts.code_health.fork_allow import apply_fork_allows
from scripts.code_health.measure import Measurer
from scripts.code_health.ruff_runner import resolve_ruff

_SEAMS = ("gitio", "compare", "apply_allows", "run", "main")


def _require_seams() -> None:
    missing = [name for name in _SEAMS if not hasattr(cli, name)]
    if missing:
        raise RuntimeError("scripts/code_health/cli.py no longer has " + ", ".join(missing)
                           + "; update scripts/code_health/fork_cli.py")


def _install(module: ModuleType, **names: object) -> None:
    """Stand in for (or put back) names Nous's code looks up on ``module`` while it runs."""
    vars(module).update(names)


def changed_names(repo: Path, base: str, head: str | None) -> set[str]:
    """Names that differ, without rename detection.

    ``-M`` on a multi-thousand-file sync dominates the code-health runtime. The trusted-parent
    scope only needs an intersection, then asks for rename status on the small result.
    """
    args = ["diff", "--name-only", "--no-renames", "-z", "--no-color", base]
    if head is not None:
        args.append(head)
    names = {path for path in gitio.git(repo, *args).split("\0") if path}
    if head is None:
        untracked = gitio.git(repo, "ls-files", "--others", "--exclude-standard", "-z")
        names.update(path for path in untracked.split("\0") if path)
    return names


def scoped_changed_files(repo: Path, base: str, head: str | None, paths: list[str]) -> list[gitio.Change]:
    """Nous's ``gitio.changed_files`` limited to ``paths``: the diff gets them as a pathspec and
    the untracked listing is filtered to them, so everything Nous does after (move pairing,
    generated files) runs unchanged on the small set."""
    if not paths:
        return []
    allow = set(paths)
    real_git = gitio.git

    def scoped_git(repo_: Path, *args: str, check: bool = True) -> str:
        if args[:1] == ("diff",) and "--name-status" in args:
            return real_git(repo_, *args, "--", *paths, check=check)
        out = real_git(repo_, *args, check=check)
        if args[:1] == ("ls-files",) and "--others" in args:
            return "\0".join(p for p in out.split("\0") if p in allow)
        return out

    _install(gitio, git=scoped_git)
    try:
        return gitio.changed_files(repo, base, head)
    finally:
        _install(gitio, git=real_git)


class _ScopedGitio:
    """Nous's ``gitio`` for one run, with ``changed_files`` limited to the files that differ from
    every trusted parent. Files identical to a trusted parent cannot keep a finding, so a full
    upstream sync must not measure those thousands of inherited files."""

    def __init__(self, parents: tuple[str, ...]) -> None:
        self._parents = parents
        self.scope: list[str] | None = None

    def __getattr__(self, name: str):
        return getattr(gitio, name)

    def changed_files(self, repo: Path, base: str, head: str | None) -> list[gitio.Change]:
        scope = changed_names(repo, base, head)
        for parent in self._parents:
            scope &= changed_names(repo, parent, head)
        self.scope = sorted(scope)
        if not scope:
            print("code health: no merge-only files outside the trusted parents", file=sys.stderr)
        return scoped_changed_files(repo, base, head, self.scope)


def _identity(finding) -> tuple[str, str, str, int]:
    return finding.path, finding.rule, finding.scope, finding.line


def _parent_identities(repo: Path, parent: str, head: str | None, scope: list[str], moves,
                       compare) -> set[tuple[str, str, str, int]]:
    """What ``parent`` itself reports about the exact head, on the scoped files."""
    changes = scoped_changed_files(repo, parent, head, scope)
    head_paths = sorted({c.new for c in changes if c.new and in_scope(c.new)})
    base_paths = sorted({c.old for c in changes if c.old and in_scope(c.old)})
    ruff = resolve_ruff(repo) if any(p.endswith(".py") for p in (*head_paths, *base_paths)) else []
    measurer = Measurer(repo, ruff, known_env=gitio.known_env_names(repo, parent),
                        first_party=gitio.first_party_names(repo, parent) | gitio.first_party_names(repo, head))
    parent_m = measurer.measure(parent, base_paths)
    head_m = measurer.measure(head, head_paths)
    return {_identity(f) for f in compare(parent_m, head_m, changes, moves)}


@contextmanager
def _fork_rules(repo: Path, head: str | None, inherited_bases: tuple[str, ...]) -> Iterator[None]:
    _require_seams()
    real_gitio, real_compare, real_allows = cli.gitio, cli.compare, cli.apply_allows
    scoped = _ScopedGitio(inherited_bases)

    def compare_with_parents(base_m, head_m, changes, moves):
        # Each trusted parent independently evaluates the exact head. The finding remains only
        # when every parent also reports that same occurrence; compare() preserves one-to-one
        # credit within each parent, so two copies cannot consume one occurrence.
        findings = real_compare(base_m, head_m, changes, moves)
        identities: set[tuple[str, str, str, int]] | None = None
        for parent in inherited_bases:
            reported = _parent_identities(repo, parent, head, scoped.scope or [], moves, real_compare)
            identities = reported if identities is None else identities & reported
        if identities is None:
            return findings
        return [f for f in findings if _identity(f) in identities]

    def allows_with_fork_list(findings, head_m):
        real_allows(findings, head_m)
        apply_fork_allows(findings)

    _install(cli, apply_allows=allows_with_fork_list)
    if inherited_bases:
        _install(cli, gitio=scoped, compare=compare_with_parents)
    try:
        yield
    finally:
        _install(cli, gitio=real_gitio, compare=real_compare, apply_allows=real_allows)


def run(repo: Path, base: str, head: str | None, as_json: bool = False,
        switch_rev: str | None = None, inherited_bases: tuple[str, ...] = ()) -> int:
    """Nous's ``cli.run`` under the fork rules; ``inherited_bases`` are the trusted parents."""
    with _fork_rules(repo, head, inherited_bases):
        return cli.run(repo, base, head, as_json=as_json, switch_rev=switch_rev)


def _require_ancestor(repo: Path, parent: str, head: str | None) -> None:
    proc = subprocess.run(["git", "merge-base", "--is-ancestor", parent, head or "HEAD"],
                          cwd=repo, capture_output=True, stdin=subprocess.DEVNULL,
                          timeout=60, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"trusted parent {parent} is not an ancestor of the head")


def trusted_parents(repo: Path, upstream_ref: str | None, base: str, head: str | None) -> tuple[str, ...]:
    """The upstream merge-bases are derived from a ref the caller fetched, never named by the change
    under test, and they must precede the head (``head`` as given on the command line).

    Two of them: what Nous had when the fork last synced (merge-base with ``base``), and what the
    head carries now (merge-base with ``head``). On a sync the second is the new cutoff, so a file
    byte-identical to it is not the fork's growth. On any other change the two are the same."""
    if not upstream_ref:
        return ()
    tip = gitio.resolve_rev(repo, upstream_ref)
    parents: list[str] = []
    for side, rev in (("base", base), ("head", head or "HEAD")):
        proc = subprocess.run(["git", "merge-base", tip, rev], cwd=repo, capture_output=True,
                              text=True, stdin=subprocess.DEVNULL, timeout=60, check=False)
        if proc.returncode != 0 or not proc.stdout.strip():
            raise RuntimeError(f"no merge-base between {upstream_ref} and the {side}")
        parent = proc.stdout.strip()
        _require_ancestor(repo, parent, head)
        if parent not in parents:
            parents.append(parent)
    return tuple(parents)


def main(argv: list[str] | None = None) -> int:
    fork = argparse.ArgumentParser(add_help=False)
    fork.add_argument("--inherited-upstream", metavar="REF")
    opts, rest = fork.parse_known_args(sys.argv[1:] if argv is None else argv)
    peek = argparse.ArgumentParser(add_help=False)
    peek.add_argument("--head")
    head_arg = peek.parse_known_args(rest)[0].head
    try:
        _require_seams()
    except RuntimeError as exc:
        print(f"code health: {exc}", file=sys.stderr)
        return 2
    real_run = cli.run

    def run_with_fork_rules(repo: Path, base: str, head: str | None, as_json: bool = False,
                            switch_rev: str | None = None) -> int:
        trusted = trusted_parents(repo, opts.inherited_upstream, base, head_arg)
        with _fork_rules(repo, head, trusted):
            return real_run(repo, base, head, as_json=as_json, switch_rev=switch_rev)

    _install(cli, run=run_with_fork_rules)
    try:
        return cli.main(rest)
    finally:
        _install(cli, run=real_run)


if __name__ == "__main__":
    raise SystemExit(main())
