"""Fork-only: scripts/ci/check_instruction_files.py on real temp git repos, plus the live tree."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "ci" / "check_instruction_files.py"
sys.path.insert(0, str(SCRIPT.parent))

import check_instruction_files as cif


def _git(repo: Path, *args: str) -> None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    proc = subprocess.run(["git", *args], cwd=repo, env=env, capture_output=True, timeout=60, check=False)
    assert proc.returncode == 0, (args, proc.stderr)


def _repo(tmp_path: Path, *, sub: bool = True) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for d in (["."] + (["pkg"] if sub else [])):
        base = repo / d
        base.mkdir(exist_ok=True)
        (base / "AGENTS.md").write_text("rules\n")
        (base / "CLAUDE.md").symlink_to("AGENTS.md")
        (base / "AGENT.md").symlink_to("AGENTS.md")
    _git(repo, "add", "-A")
    return repo


def test_clean_tree_passes(tmp_path):
    assert cif.violations(_repo(tmp_path)) == []


def test_regular_file_fails(tmp_path):
    repo = _repo(tmp_path)
    (repo / "CLAUDE.md").unlink()
    (repo / "CLAUDE.md").write_text("@AGENTS.md\n")
    _git(repo, "add", "-A")
    assert any("CLAUDE.md: must be a symlink" in v for v in cif.violations(repo))


def test_wrong_target_fails(tmp_path):
    repo = _repo(tmp_path)
    (repo / "pkg" / "AGENT.md").unlink()
    (repo / "pkg" / "AGENT.md").symlink_to("../AGENTS.md")
    _git(repo, "add", "-A")
    assert any("pkg/AGENT.md: symlink target" in v for v in cif.violations(repo))


def test_orphan_fails(tmp_path):
    repo = _repo(tmp_path)
    _git(repo, "rm", "-q", "-f", "pkg/AGENTS.md")
    found = cif.violations(repo)
    assert any("pkg/CLAUDE.md: orphan" in v for v in found)
    assert any("pkg/AGENT.md: orphan" in v for v in found)


def test_missing_symlink_fails(tmp_path):
    repo = _repo(tmp_path)
    _git(repo, "rm", "-q", "-f", "pkg/AGENT.md")
    assert any("missing pkg/AGENT.md" in v for v in cif.violations(repo))


def test_other_instruction_files_fail(tmp_path):
    repo = _repo(tmp_path)
    (repo / "SWITCHROOM.md").write_text("x\n")
    (repo / "pkg" / "agents.md").write_text("x\n")
    _git(repo, "add", "-A")
    found = cif.violations(repo)
    assert any("SWITCHROOM.md: instruction file not allowed" in v for v in found)
    assert any("pkg/agents.md: wrong letter case" in v for v in found)


def test_agents_md_must_not_be_a_symlink(tmp_path):
    repo = _repo(tmp_path)
    (repo / "pkg" / "AGENTS.md").unlink()
    (repo / "pkg" / "AGENTS.md").symlink_to("../AGENTS.md")
    _git(repo, "add", "-A")
    assert any("pkg/AGENTS.md: AGENTS.md is the real file" in v for v in cif.violations(repo))


def test_live_tree_is_clean():
    assert cif.violations(REPO) == []
