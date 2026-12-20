"""Fork-only: scripts/ci/upstream_ancestry_guard.py keeps NousResearch main an ancestor.

Synthetic histories reproduce #412: a sync PR that is a true merge on its branch, then
lands through a SQUASH merge queue as a one-parent commit with the same tree.
"""

from __future__ import annotations

import runpy
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
GUARD = runpy.run_path(str(ROOT / "scripts/ci/upstream_ancestry_guard.py"))
UP = "refs/remotes/upstream/main"


def g(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


def commit(repo: Path, name: str, msg: str) -> str:
    (repo / name).write_text(msg + "\n")
    g(repo, "add", "-A")
    g(repo, "commit", "-qm", msg)
    return g(repo, "rev-parse", "HEAD")


def squash_of(repo: Path, merged: str, parent: str, subject: str) -> str:
    """What a SQUASH queue lands: the PR head's tree on one parent."""
    return g(repo, "commit-tree", f"{merged}^{{tree}}", "-p", parent, "-m", subject)


@pytest.fixture
def repo(tmp_path: Path) -> dict[str, str | Path]:
    r = tmp_path / "fork"
    r.mkdir()
    g(r, "init", "-q", "-b", "main")
    u1 = commit(r, "up.txt", "upstream one")
    g(r, "branch", "up", u1)
    f1 = commit(r, "fork.txt", "fork one")
    g(r, "checkout", "-q", "up")
    u2 = commit(r, "up.txt", "upstream two")
    u3 = commit(r, "up2.txt", "upstream three")
    g(r, "update-ref", UP, u3)
    g(r, "checkout", "-q", "main")
    # Sync PR head: a real merge of upstream u3 into fork main.
    g(r, "checkout", "-q", "-b", "sync", f1)
    g(r, "merge", "-q", "--no-ff", "--no-edit", u3)
    pr_head = g(r, "rev-parse", "HEAD")
    g(r, "checkout", "-q", "main")
    return {"repo": r, "u1": u1, "u2": u2, "u3": u3, "f1": f1, "pr_head": pr_head}


def check_main(h, head):
    return GUARD["check_main"](str(h["repo"]), head, UP)


def check_queue(h, base, queue, pr_head):
    return GUARD["check_queue"](str(h["repo"]), base, queue, pr_head, UP, "7")


def test_true_merge_sync_on_main_passes(repo):
    r = repo["repo"]
    merged = g(r, "commit-tree", f"{repo['pr_head']}^{{tree}}", "-p", repo["f1"],
               "-p", repo["u3"], "-m", f"Merge pull request #7 from o/nous-sync/20261214-{repo['u3'][:10]}")
    ok, msg = check_main(repo, merged)
    assert ok, msg


def test_squashed_sync_on_main_fails_with_repair_recipe(repo):
    r = repo["repo"]
    squashed = squash_of(r, repo["pr_head"], repo["f1"],
                         f"Nous alignment: merge NousResearch main {repo['u3'][:11]} (#7)")
    assert g(r, "diff", repo["pr_head"], squashed) == ""  # same content, ancestry gone
    ok, msg = check_main(repo, squashed)
    assert not ok
    assert "Nous ancestry lost" in msg and repo["u3"][:11] in msg and "-s ours" in msg


def test_later_fork_commits_do_not_hide_a_squashed_sync(repo):
    r = repo["repo"]
    squashed = squash_of(r, repo["pr_head"], repo["f1"],
                         f"chore(core): reconcile Nous upstream {repo['u3'][:12]}")
    later = g(r, "commit-tree", f"{squashed}^{{tree}}", "-p", squashed, "-m", "fix: dashboard (#8)")
    ok, _ = check_main(repo, later)
    assert not ok


def test_tree_identical_ours_merge_repairs_without_changing_content(repo):
    r = repo["repo"]
    squashed = squash_of(r, repo["pr_head"], repo["f1"],
                         f"Nous alignment: merge NousResearch main {repo['u3'][:11]} (#7)")
    brought = g(r, "merge-base", repo["pr_head"], UP)
    assert brought == repo["u3"]
    repair = g(r, "commit-tree", f"{squashed}^{{tree}}", "-p", squashed, "-p", brought,
               "-m", "Record Nous ancestry lost by the #7 squash")
    assert g(r, "rev-parse", f"{repair}^{{tree}}") == g(r, "rev-parse", f"{squashed}^{{tree}}")
    ok, msg = check_main(repo, repair)
    assert ok, msg
    assert g(r, "merge-base", repair, UP) == repo["u3"]


def test_recording_an_older_upstream_than_claimed_still_fails(repo):
    r = repo["repo"]
    squashed = squash_of(r, repo["pr_head"], repo["f1"],
                         f"Nous alignment: merge NousResearch main {repo['u3'][:11]} (#7)")
    partial = g(r, "commit-tree", f"{squashed}^{{tree}}", "-p", squashed, "-p", repo["u2"],
                "-m", "partial repair")
    ok, _ = check_main(repo, partial)
    assert not ok


@pytest.mark.parametrize("subject", [
    # Ordinary PRs that port or cite a newer upstream commit (#87 and KEN-330 were real).
    "Align X with Nous {sha} (#9)",
    "house: align with Nous {sha} (#87)",
    "chore(core): reconcile Nous upstream {sha} and retain house seams (KEN-330) (#28)",
    "fix(gateway): port Nous merge {sha} for queue drain (#10)",
    "Merge Nous {sha} into house main (#78)",
    "Nous alignment: merge NousResearch main {sha} plus fork fixes (#11)",
    "Merge pull request #12 from o/feature/nous-sync-{sha}",
    "Align with Nous main deadbeefcafe (Nous upstream sync, automated)",  # not on upstream
])
def test_non_claims_are_ignored(repo, subject):
    r = repo["repo"]
    subject = subject.format(sha=repo["u3"][:11])
    head = g(r, "commit-tree", f"{repo['f1']}^{{tree}}", "-p", repo["f1"], "-m", subject)
    ok, msg = check_main(repo, head)
    assert ok, msg


@pytest.mark.parametrize("title", [
    "Align with Nous main {sha} (Nous upstream sync, automated) (#7)",
    "chore(core): reconcile Nous upstream {sha} (#7)",
    "Nous alignment: merge NousResearch main {sha} (#7)",
])
def test_each_sync_bot_title_is_a_claim(repo, title):
    r = repo["repo"]
    squashed = squash_of(r, repo["pr_head"], repo["f1"], title.format(sha=repo["u3"][:11]))
    ok, _ = check_main(repo, squashed)
    assert not ok


def test_queue_squash_of_a_sync_pr_fails_before_landing(repo):
    r = repo["repo"]
    queue = squash_of(r, repo["pr_head"], repo["f1"], "Nous alignment (#7)")
    ok, msg = check_queue(repo, repo["f1"], queue, repo["pr_head"])
    assert not ok
    assert "MERGE" in msg and "(1 parent)" in msg


def test_queue_merge_of_a_sync_pr_passes(repo):
    r = repo["repo"]
    queue = g(r, "commit-tree", f"{repo['pr_head']}^{{tree}}", "-p", repo["f1"],
              "-p", repo["pr_head"], "-m", "Merge pull request #7")
    ok, msg = check_queue(repo, repo["f1"], queue, repo["pr_head"])
    assert ok, msg


def test_queue_squash_of_an_ordinary_pr_passes(repo):
    r = repo["repo"]
    g(r, "checkout", "-q", "-b", "feat", repo["f1"])
    head = commit(r, "feat.txt", "feature")
    queue = squash_of(r, head, repo["f1"], "feat (#8)")
    ok, msg = check_queue(repo, repo["f1"], queue, head)
    assert ok and "no new NousResearch" in msg


def test_queue_pr_that_only_merges_main_back_in_passes(repo):
    r = repo["repo"]
    synced = g(r, "commit-tree", f"{repo['pr_head']}^{{tree}}", "-p", repo["f1"],
               "-p", repo["u3"], "-m", "sync")
    g(r, "checkout", "-q", "-b", "feat2", repo["f1"])
    commit(r, "feat.txt", "feature")
    g(r, "merge", "-q", "--no-edit", synced)
    head = g(r, "rev-parse", "HEAD")
    queue = squash_of(r, head, synced, "feat (#9)")
    ok, msg = check_queue(repo, synced, queue, head)
    assert ok, msg


def check_offline(h, base, queue, pr_head):
    return GUARD["check_queue"](str(h["repo"]), base, queue, pr_head, "refs/remotes/missing", "7")


def test_offline_queue_passes_an_ordinary_squashed_pr(repo):
    r = repo["repo"]
    g(r, "checkout", "-q", "-b", "feat3", repo["f1"])
    commit(r, "feat.txt", "feature")
    g(r, "checkout", "-q", "-b", "feat3b", repo["f1"])
    commit(r, "other.txt", "main moved")
    moved = g(r, "rev-parse", "HEAD")
    g(r, "checkout", "-q", "feat3")
    g(r, "merge", "-q", "--no-edit", moved)  # merges (newer) fork main back in
    head = g(r, "rev-parse", "HEAD")
    ok, msg = check_offline(repo, moved, squash_of(r, head, moved, "feat (#10)"), head)
    assert ok and "unavailable" in msg


def test_offline_queue_passes_a_true_merge_entry(repo):
    r = repo["repo"]
    queue = g(r, "commit-tree", f"{repo['pr_head']}^{{tree}}", "-p", repo["f1"],
              "-p", repo["pr_head"], "-m", "Merge pull request #7")
    ok, _ = check_offline(repo, repo["f1"], queue, repo["pr_head"])
    assert ok


def test_offline_queue_fails_a_squashed_entry_it_cannot_prove_safe(repo):
    r = repo["repo"]
    queue = squash_of(r, repo["pr_head"], repo["f1"], "Nous alignment (#7)")
    ok, msg = check_offline(repo, repo["f1"], queue, repo["pr_head"])
    assert not ok and "cannot be proven" in msg


@pytest.mark.parametrize(("ref", "expected"), [
    ("refs/heads/gh-readonly-queue/main/pr-412-" + "a" * 40, "412"),
    ("gh-readonly-queue/main/pr-7-" + "0" * 40, "7"),
    ("refs/heads/main", None),
    ("gh-readonly-queue/main/pr-7-abc", None),
])
def test_queue_ref_parsing(ref, expected):
    assert GUARD["pr_number_from_ref"](ref) == expected


def test_cli_exit_codes(repo):
    r = repo["repo"]
    squashed = squash_of(r, repo["pr_head"], repo["f1"],
                         f"Nous alignment: merge NousResearch main {repo['u3'][:11]} (#7)")
    main = GUARD["main"]
    assert main(["--repo-dir", str(r), "--upstream", UP, "main", "--head", squashed]) == 1
    assert main(["--repo-dir", str(r), "--upstream", UP, "main", "--head", repo["f1"]]) == 0
    assert main(["--repo-dir", str(r), "--upstream", "refs/nope", "main"]) == 2


def test_main_alert_only_reports_loudly_but_never_fails(repo, tmp_path, monkeypatch, capsys):
    r = repo["repo"]
    squashed = squash_of(r, repo["pr_head"], repo["f1"],
                         f"Nous alignment: merge NousResearch main {repo['u3'][:11]} (#7)")
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    main = GUARD["main"]
    assert main(["--repo-dir", str(r), "--upstream", UP, "main", "--head", squashed,
                 "--alert-only"]) == 0
    assert "::error title=Upstream ancestry::Nous ancestry lost" in capsys.readouterr().out
    assert "ACTION NEEDED" in summary.read_text()
    # Upstream missing (fetch failed): still no failure in alert-only mode.
    assert main(["--repo-dir", str(r), "--upstream", "refs/nope", "main", "--alert-only"]) == 0
