"""Fork-only code-health ratchet assertions (inherited-base alignment)."""

from __future__ import annotations

from scripts.code_health import cli as health_cli
from scripts.code_health.cli import main as health_main, run
from tests.scripts.test_code_health import _LEGACY, _SWALLOW, _commit, _git, _repo


def test_two_parent_credit_is_occurrence_scoped_on_synthetic_merge_and_followup(tmp_path, capsys):
    repo, root = _repo(tmp_path)
    fork = _commit(repo, {"pkg/fork.py": _SWALLOW})
    _git(repo, "checkout", "-q", "-b", "upstream", root)
    upstream = _commit(repo, {"pkg/upstream.py": _SWALLOW})
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "--no-ff", "-q", "upstream", "-m", "synthetic PR merge")
    merged = _git(repo, "rev-parse", "HEAD")
    assert run(repo, root, merged) == 1  # ordinary single-base behavior is unchanged
    capsys.readouterr()
    assert run(repo, root, merged, inherited_bases=(fork, upstream)) == 0
    capsys.readouterr()

    source = (repo / "pkg/upstream.py").read_text(encoding="utf-8")
    _commit(repo, {"pkg/upstream.py": source + "\n\n" + _SWALLOW.replace("other", "copy")})
    head = _git(repo, "rev-parse", "HEAD")
    assert run(repo, root, head, inherited_bases=(fork, upstream)) == 1
    assert "pkg/upstream.py" in capsys.readouterr().out


def test_growth_above_both_parent_caps_still_blocks(tmp_path, capsys):
    repo, root = _repo(tmp_path)
    lower = _LEGACY
    higher = lower + "    if x == 99:\n        return 99\n"
    fork = _commit(repo, {"pkg/fork_metric.py": lower + "\n\n" + _SWALLOW})
    _git(repo, "checkout", "-q", "-b", "upstream", root)
    upstream = _commit(repo, {"pkg/up_metric.py": higher + "\n\n" + _SWALLOW})
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "--no-ff", "-q", "upstream", "-m", "synthetic PR merge")
    merged = _git(repo, "rev-parse", "HEAD")
    largest = higher + "    if x == 100:\n        return 100\n"
    head = _commit(repo, {"pkg/up_metric.py": largest + "    if x == 101:\n        return 101\n\n\n" + _SWALLOW})
    assert run(repo, root, head, inherited_bases=(fork, upstream)) == 1
    assert "CC" in capsys.readouterr().out
    assert merged in _git(repo, "log", "--format=%H", "-3")


def test_missing_and_nonancestor_parent_fail_closed(tmp_path, capsys, monkeypatch):
    repo, base = _repo(tmp_path)
    monkeypatch.setattr(health_cli.gitio, "repo_root", lambda _start: repo)
    head = _commit(repo, {"pkg/new.py": _LEGACY + "\n\n" + _SWALLOW})
    assert health_main(["--base", base, "--head", head,
                        "--inherited-base", "deadbeef"]) == 2
    assert "failed" in capsys.readouterr().err

    _git(repo, "checkout", "-q", "-b", "other", base)
    unrelated = _commit(repo, {"pkg/unrelated.py": _SWALLOW})
    monkeypatch.setattr(health_cli, "_TRUSTED_ALIGNMENT_PARENTS", frozenset((unrelated,)))
    assert health_main(["--base", base, "--head", head,
                        "--inherited-base", unrelated]) == 2
    assert "not an ancestor" in capsys.readouterr().err
