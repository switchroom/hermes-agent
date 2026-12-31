"""Fork-only code-health CLI assertions (scripts/code_health/fork_cli.py: trusted parents)."""

from __future__ import annotations

from scripts.code_health import fork_cli as cli
from tests.scripts.test_code_health_cli import _SWALLOW, _commit, _engine_repo, _git, _ratchet_repo


def test_cli_two_parent_intersection_credits_inherited_occurrences_once(tmp_path, capsys):
    repo, root = _ratchet_repo(tmp_path)
    common = _commit(repo, {"pkg/common.py": _SWALLOW})
    _git(repo, "checkout", "-q", "-b", "other", common)
    other = _commit(repo, {"pkg/other.py": _SWALLOW})
    _git(repo, "checkout", "-q", "main")
    fork = _commit(repo, {"pkg/fork.py": _SWALLOW})
    _git(repo, "merge", "--no-ff", "-q", "other", "-m", "synthetic two-parent merge")
    merged = _git(repo, "rev-parse", "HEAD")

    # Each parent independently owns its inherited occurrence; intersection accepts the merge.
    assert cli.run(repo, root, merged, inherited_bases=(fork, other)) == 0
    capsys.readouterr()

    # A common-ancestor occurrence is present in both parents, but earns one credit, not two.
    copied = _commit(repo, {"pkg/copy.py": _SWALLOW})
    assert cli.run(repo, common, copied, inherited_bases=(fork, other)) == 1
    assert "pkg/copy.py" in capsys.readouterr().out

    # Copying an occurrence already present in only one of two parents is likewise new.
    _git(repo, "checkout", "-q", "-b", "single-parent", root)
    left = _commit(repo, {"pkg/left.py": _SWALLOW})
    _git(repo, "checkout", "-q", "-b", "right", root)
    right = _commit(repo, {"pkg/right.py": "def right():\n    return 1\n"})
    _git(repo, "checkout", "-q", "single-parent")
    _git(repo, "merge", "--no-ff", "-q", "right", "-m", "synthetic merge")
    candidate = _commit(repo, {"pkg/copied-left.py": _SWALLOW})
    assert cli.run(repo, root, candidate, inherited_bases=(left, right)) == 1
    assert "pkg/copied-left.py" in capsys.readouterr().out


def test_sync_merge_trusts_the_new_upstream_cutoff_but_not_fork_edits(tmp_path, capsys):
    repo, _root = _ratchet_repo(tmp_path)
    old = _commit(repo, {"pkg/common.py": _SWALLOW})
    _git(repo, "checkout", "-q", "-b", "upstream", old)
    cutoff = _commit(repo, {"pkg/nous.py": _SWALLOW})
    _git(repo, "checkout", "-q", "main")
    fork = _commit(repo, {"pkg/fork.py": "def fork():\n    return 1\n"})
    _git(repo, "merge", "--no-ff", "-q", "upstream", "-m", "sync")
    synced = _git(repo, "rev-parse", "HEAD")

    parents = cli.trusted_parents(repo, "upstream", fork, synced)
    assert parents == (old, cutoff)
    assert cli.run(repo, fork, synced, inherited_bases=parents) == 0
    capsys.readouterr()

    edited = _commit(repo, {"pkg/added.py": _SWALLOW})
    assert cli.run(repo, fork, edited, inherited_bases=cli.trusted_parents(repo, "upstream", fork, edited)) == 1
    assert "pkg/added.py" in capsys.readouterr().out
