"""Fork-only code-health ratchet assertions (scripts/code_health/fork_cli.py: trusted parents)."""

from __future__ import annotations

from pathlib import Path

from scripts.code_health import cli as health_cli
from scripts.code_health.fork_cli import main as health_main, run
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


def test_missing_and_nonancestor_upstream_fail_closed(tmp_path, capsys, monkeypatch):
    repo, base = _repo(tmp_path)
    monkeypatch.setattr(health_cli.gitio, "repo_root", lambda _start: repo)
    head = _commit(repo, {"pkg/new.py": _LEGACY + "\n\n" + _SWALLOW})
    assert health_main(["--base", base, "--head", head,
                        "--inherited-upstream", "deadbeef"]) == 2
    assert "failed" in capsys.readouterr().err

    # A trusted parent that is not in the head's history is rejected, not trusted.
    _git(repo, "checkout", "-q", "-b", "other", base)
    unrelated = _commit(repo, {"pkg/unrelated.py": _SWALLOW})
    assert health_main(["--base", unrelated, "--head", head,
                        "--inherited-upstream", unrelated]) == 2
    assert "not an ancestor" in capsys.readouterr().err


def test_nous_engine_is_left_as_found_after_a_fork_run(tmp_path, capsys):
    repo, root = _repo(tmp_path)
    before = (health_cli.gitio, health_cli.compare, health_cli.apply_allows, health_cli.run, health_cli.gitio.git)
    head = _commit(repo, {"pkg/new.py": _SWALLOW})
    assert run(repo, root, head, inherited_bases=(root,)) == 1
    capsys.readouterr()
    assert before == (health_cli.gitio, health_cli.compare, health_cli.apply_allows, health_cli.run,
                      health_cli.gitio.git)


def test_a_renamed_engine_seam_fails_the_run_instead_of_dropping_the_fork_rules(tmp_path, capsys, monkeypatch):
    repo, base = _repo(tmp_path)
    monkeypatch.setattr(health_cli.gitio, "repo_root", lambda _start: repo)
    monkeypatch.delattr(health_cli, "apply_allows")
    assert health_main(["--base", base]) == 2
    assert "fork_cli.py" in capsys.readouterr().err


def _trimmed_fork(tmp_path: Path) -> tuple[Path, str, str, str]:
    """root has a big file; Nous later touches an unrelated file; the fork trims the big one."""
    repo, _ = _repo(tmp_path)
    big = _LEGACY + "    if x == 99:\n        return 99\n"
    root = _commit(repo, {"pkg/nous.py": big})
    _git(repo, "checkout", "-q", "-b", "nous", root)
    nous = _commit(repo, {"pkg/other_nous.py": "X = 1\n"})
    _git(repo, "checkout", "-q", "main")
    _git(repo, "reset", "-q", "--hard", root)
    fork = _commit(repo, {"pkg/nous.py": "def legacy(x):\n    return x\n"})
    return repo, root, nous, fork


def test_byte_identical_upstream_restore_is_not_growth(tmp_path, capsys):
    repo, root, _nous, fork = _trimmed_fork(tmp_path)
    head = _commit(repo, {"pkg/nous.py": _git(repo, "show", f"{root}:pkg/nous.py")})
    assert run(repo, fork, head) == 1  # without the upstream parent the restore is growth
    capsys.readouterr()
    assert run(repo, fork, head, inherited_bases=(root,)) == 0


def test_inherited_upstream_flag_derives_merge_base_and_still_blocks_edits(tmp_path, capsys, monkeypatch):
    repo, root, nous, fork = _trimmed_fork(tmp_path)
    monkeypatch.setattr(health_cli.gitio, "repo_root", lambda _start: repo)
    original = _git(repo, "show", f"{root}:pkg/nous.py")
    restore = _commit(repo, {"pkg/nous.py": original})
    assert health_main(["--base", fork, "--head", restore]) == 1
    capsys.readouterr()
    assert health_main(["--base", fork, "--head", restore, "--inherited-upstream", nous]) == 0
    capsys.readouterr()
    edited = _commit(repo, {"pkg/nous.py": original + "    if x == 100:\n        return 100\n"})
    assert health_main(["--base", fork, "--head", edited, "--inherited-upstream", nous]) == 1
    capsys.readouterr()
    # An upstream tip with no common history is rejected, not trusted.
    _git(repo, "checkout", "-q", "--orphan", "unrelated")
    _git(repo, "rm", "-rqf", ".")
    stranger = _commit(repo, {"z.py": "Z = 1\n"})
    _git(repo, "checkout", "-q", "main")
    assert health_main(["--base", fork, "--head", restore, "--inherited-upstream", stranger]) == 2
