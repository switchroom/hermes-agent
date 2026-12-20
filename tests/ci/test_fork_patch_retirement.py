"""Only fixes present at the frozen cutoff can trigger a retirement review."""
import runpy
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
WATCHER = runpy.run_path(str(ROOT / "scripts/ci/fork_patch_retirement.py"))
verdict = WATCHER["verdict"]
report = WATCHER["report"]


def test_retest_requires_ancestry_and_remaining_diff(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    def git(*args):
        return subprocess.check_output(
            ["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid", *args], text=True
        ).strip()

    def save(text):
        Path("fix.py").write_text(text, encoding="utf-8")
        git("add", "fix.py")
        git("commit", "-qm", "fixture")
        return git("rev-parse", "HEAD")

    git("init", "-q")
    base = save("before")
    fixed = save("upstream fix")
    head = save("different fork fix")
    pr = {"merged": True, "merge_commit_sha": fixed}
    assert verdict(pr, base, head, ["fix.py"]) == "Outside cutoff"
    assert verdict(pr, fixed, head, ["fix.py"]) == "Retest"
    assert verdict(pr, fixed, head, ["other.py"]) == "Paths match"
    assert verdict(pr, fixed, fixed, ["fix.py"]) == "Paths match"


@pytest.mark.parametrize("state, expected", [("closed", "Closed without merge"), ("open", "Open")])
def test_unmerged_pr_is_never_a_candidate(state, expected):
    assert verdict({"state": state, "merged": False}, "tip", "head", []) == expected


def test_bad_commit_is_inconclusive():
    pr = {"merged": True, "merge_commit_sha": "--all"}
    assert verdict(pr, "tip", "head", []) == "Unknown merge commit"


def test_partial_outage_and_conflict_use_premerge_base():
    def lookup(number):
        if number == 123873:
            raise TimeoutError("offline")
        return {"merged": True, "merge_commit_sha": "a" * 40}

    def compare(*args):
        if args[0] == "merge-base":
            return 0
        assert args[2:4] == ("cutoff", "original")
        return 1

    body = report({"base": "original", "cutoff": "cutoff"}, lookup, compare)
    assert "Unavailable" in body and "Retest" in body
    assert "test_auto_voice_reply_text_first.py" in body


def test_sync_candidate_takes_precedence_over_base():
    def compare(*args):
        if args[0] == "merge-base":
            return 0
        assert args[2:4] == ("tip", "candidate")
        return 0

    body = report({"head": "candidate", "base": "old", "cutoff": "tip"},
                  lambda _: {"merged": True, "merge_commit_sha": "f" * 40}, compare)
    assert body.count("Paths match") == len(WATCHER["WATCH"])
