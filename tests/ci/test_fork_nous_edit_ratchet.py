"""Fork-only: scripts/ci/fork_nous_edit_ratchet.py on a real temporary git history."""
from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("fork_nous_edit_ratchet", ROOT / "scripts/ci/fork_nous_edit_ratchet.py")
ratchet = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ratchet)


def run(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True,
                          encoding="utf-8", timeout=60).stdout.strip()


def commit(repo: Path, files: dict[str, str], message: str) -> str:
    for name, text in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    run(repo, "add", "-A")
    run(repo, "commit", "-q", "-m", message)
    return run(repo, "rev-parse", "HEAD")


@pytest.fixture
def fork(tmp_path, monkeypatch):
    """Nous main with two product files; fork main edits one of them and adds a fork-only file."""
    for key in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(key, raising=False)
    repo = tmp_path / "repo"
    repo.mkdir()
    run(repo, "init", "-q", "-b", "nous")
    run(repo, "config", "user.email", "ci@example.invalid")
    run(repo, "config", "user.name", "ci")
    commit(repo, {"core/a.py": "a\n", "core/b.py": "b\n", "tests/test_a.py": "t\n"}, "nous")
    run(repo, "branch", "upstream")
    run(repo, "checkout", "-q", "-b", "main")
    commit(repo, {"core/a.py": "a fork\n", "fork_only.py": "f\n"}, "fork")
    monkeypatch.chdir(repo)
    return repo


def judge(base: str, head: str, body: str | None = None) -> tuple[int, str]:
    return ratchet.judge(base, head, "upstream", body)


def test_a_new_edit_to_a_nous_file_fails_and_names_it(fork):
    base = run(fork, "rev-parse", "main")
    head = commit(fork, {"core/b.py": "b fork\n"}, "edit b")
    code, message = judge(base, head)
    assert code == 1
    assert "1 -> 2" in message and "core/b.py" in message


def test_a_nous_reference_in_the_body_allows_it(fork):
    base = run(fork, "rev-parse", "main")
    head = commit(fork, {"core/b.py": "b fork\n"}, "edit b")
    assert judge(base, head, "Tracks NousResearch/hermes-agent#123")[0] == 0
    assert judge(base, head, "https://github.com/NousResearch/hermes-agent/pull/9")[0] == 0
    assert judge(base, head, "switchroom/hermes-agent#123")[0] == 1


def test_fork_only_files_tests_and_already_edited_files_pass(fork):
    base = run(fork, "rev-parse", "main")
    head = commit(fork, {"fork_two.py": "x\n", "tests/test_a.py": "t2\n", "core/a.py": "a fork 2\n",
                         "docs/notes.md": "n\n"}, "fork-only work")
    assert judge(base, head)[0] == 0


def test_restoring_a_file_to_stock_passes_and_is_reported(fork):
    base = run(fork, "rev-parse", "main")
    head = commit(fork, {"core/a.py": "a\n"}, "back to stock")
    code, message = judge(base, head)
    assert code == 0 and "1 -> 0" in message and "Back to stock: core/a.py" in message


def test_deleting_a_nous_file_counts_as_an_edit(fork):
    base = run(fork, "rev-parse", "main")
    run(fork, "rm", "-q", "core/b.py")
    run(fork, "commit", "-q", "-m", "drop b")
    assert judge(base, run(fork, "rev-parse", "HEAD"))[0] == 1


def test_a_nous_sync_is_never_compared(fork):
    base = run(fork, "rev-parse", "main")
    run(fork, "checkout", "-q", "upstream")
    commit(fork, {"core/c.py": "c\n"}, "nous moves on")
    run(fork, "checkout", "-q", "-b", "sync", "main")
    run(fork, "merge", "-q", "--no-edit", "upstream")
    head = commit(fork, {"core/b.py": "conflict resolution\n"}, "resolve")
    code, message = judge(base, head)
    assert code == 0 and "Nous sync" in message


def test_missing_nous_main_warns_and_passes(fork, capsys):
    assert ratchet.main(["--base", "main", "--head", "main", "--upstream", "refs/remotes/nowhere/main"]) == 0
    assert "missing" in capsys.readouterr().out


def test_shipped_markdown_counts_but_doc_markdown_does_not():
    assert ratchet.is_product("skills/devops/sdlc-review/SKILL.md")
    assert ratchet.is_product("gateway/platforms/ADDING_A_PLATFORM.md")
    assert ratchet.is_product("web/src/pages/SessionsPage.tsx")
    assert ratchet.is_product("agent/testing_helpers.py")
    assert ratchet.is_product("hermes_cli/approvals_test.py")  # the `hermes approvals test` command
    for doc in ("README.md", "AGENTS.md", "tools/AGENTS.md", "plugins/x/README.md", "docs/a.md",
                "apps/docs/content/en/x.mdx", "tests/fixtures/a.json", "uv.lock", "contributors/emails/a",
                "web/src/pages/SessionsPage.test.tsx", "ui-tui/src/__tests__/a.tsx", "skills/x/tests/test_a.py",
                "nix/tests/a.nix", "agent/conftest.py", "apps/desktop/src/a.spec.ts"):
        assert not ratchet.is_product(doc), doc

