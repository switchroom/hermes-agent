"""Fork-only: the install-hook check that runs after scan_supply_chain.py in the repo-guards step."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts" / "ci"
ENV = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
ENV.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="A",
           GIT_AUTHOR_EMAIL="a@example.com", GIT_COMMITTER_NAME="A", GIT_COMMITTER_EMAIL="a@example.com")


def git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, env=ENV, capture_output=True, text=True,
                          check=True, stdin=subprocess.DEVNULL, timeout=60).stdout.strip()


def commit(repo: Path, files: dict[str, str]) -> str:
    for rel, content in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(content)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "c")
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    commit(root, {"README": "x\n"})
    return root


def run_step(tmp_path: Path, repo: Path, base: str, head: str, **env: str) -> tuple[str, str]:
    """Run the workflow step (scan, then the fork scan); return (last ``found`` value, report text)."""
    temp = tmp_path / "runner-temp"
    temp.mkdir(exist_ok=True)
    output = tmp_path / "github-output"
    output.unlink(missing_ok=True)
    (temp / "supply-chain-findings.md").unlink(missing_ok=True)
    full = dict(ENV, RUNNER_TEMP=str(temp), GITHUB_OUTPUT=str(output), _HERMES_PR_BASE_SHA=base,
                _HERMES_PR_HEAD_SHA=head, **env)
    for argv in (("scan_supply_chain.py", "patterns"), ("fork_install_hook_scan.py",)):
        done = subprocess.run([sys.executable, str(SCRIPTS / argv[0]), *argv[1:]], cwd=repo, env=full,
                              capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120, check=False)
        assert done.returncode == 0, done.stderr
    found = dict(line.split("=", 1) for line in output.read_text().splitlines())["found"]
    report = temp / "supply-chain-findings.md"
    return found, report.read_text(encoding="utf-8") if report.exists() else ""


def test_install_hook_file_fires_and_ci_reviewed_waives_it(repo, tmp_path):
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, {"sitecustomize.py": "print(1)\n", "ok.py": "print(2)\n"})

    found, report = run_step(tmp_path, repo, base, head, CI_REVIEWED="false")
    assert found == "true"
    assert "Install-hook file added or modified" in report
    assert "sitecustomize.py" in report and "ok.py" not in report
    assert report.endswith("```\n\n")  # same framing as the original in-scanner report

    found, report = run_step(tmp_path, repo, base, head, CI_REVIEWED="true")
    assert found == "false"
    assert report == ""


def test_clean_pr_passes_and_hook_joins_a_payload_finding(repo, tmp_path):
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, {"ok.py": "print(1)\n"})
    assert run_step(tmp_path, repo, base, head, CI_REVIEWED="false") == ("false", "")

    payload = "exec(" + "base64." + "b64decode" + "(blob))\n"
    head = commit(repo, {"evil.py": payload, "setup.py": "x = 1\n"})
    found, report = run_step(tmp_path, repo, base, head, CI_REVIEWED="false")
    assert found == "true"
    assert "base64 decode + exec/eval combo" in report
    assert "Install-hook file added or modified" in report
