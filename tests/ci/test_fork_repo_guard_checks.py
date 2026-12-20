"""Fork-only repo-guard assertions (kept out of upstream's test_repo_guard_checks.py)."""

from __future__ import annotations

from tests.ci import test_repo_guard_checks as _guard
from tests.ci.test_repo_guard_checks import commit, git

# Upstream's fixtures, bound as attributes so pytest collects them here without a
# by-name import that the test parameters would shadow.
repo = _guard.repo
step = _guard.step


def test_contributor_check_skips_authors_merged_in_from_another_history(repo, step):
    """An upstream sync brings upstream authors in through a merge's second parent.

    Only the PR's own first-parent commits are checked, read from the PR head while the
    checkout is the PR merge ref.
    """
    base = git(repo, "rev-parse", "HEAD").strip()
    git(repo, "checkout", "-q", "-b", "upstream")
    commit(repo, {"up": "1"}, author=("Upstream Dev", "upstream-dev@example.net"))
    git(repo, "checkout", "-q", "-b", "sync", base)
    git(repo, "merge", "-q", "--no-ff", "--no-edit", "upstream")
    head = commit(repo, {"fix": "1"})
    git(repo, "checkout", "-q", "--detach", base)
    git(repo, "merge", "-q", "--no-ff", "--no-edit", head)  # the PR merge ref
    assert step.run(repo, "fork_check_contributor_emails.py", _HERMES_PR_HEAD_SHA=head).returncode == 0

    git(repo, "checkout", "-q", "sync")
    own = commit(repo, {"own": "1"}, author=("Zoë New", "zoe@example.net"))
    failed = step.run(repo, "fork_check_contributor_emails.py", _HERMES_PR_HEAD_SHA=own)
    assert failed.returncode == 1
    assert "zoe@example.net" in failed.stdout
    assert "upstream-dev@example.net" not in failed.stdout
