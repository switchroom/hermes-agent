"""The daily Nous sync: what it merges, what it refuses, and which results are red."""

from __future__ import annotations

import json
import subprocess

import pytest

from scripts.ci import fork_nous_sync as sync

ID = ("-c", "user.name=t", "-c", "user.email=t@example.com")
SURFACE = sync.SURFACE + "tools.json"
TAGGED = "on:\n  push:\n    tags: ['v*']\n"


def git(cwd, *args):
    return subprocess.run(["git", *ID, *args], cwd=cwd, check=True, capture_output=True, text=True,
                          encoding="utf-8").stdout.strip()


def commit(repo, files, message="c"):
    for name, text in files.items():
        path = repo / name
        if text is None:
            path.unlink()
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path):
    """(nous, fork): the fork is a clone with one commit of its own."""
    nous, fork = tmp_path / "nous", tmp_path / "fork"
    nous.mkdir()
    git(nous, "init", "-qb", "main")
    commit(nous, {"core.py": "a\n", SURFACE: "0\n", ".github/workflows/old.yml": "on: push\n"})
    git(tmp_path, "clone", "-q", str(nous), str(fork))
    commit(fork, {"addon.py": "ours\n"})
    return nous, fork


def merge(repos, tmp_path):
    nous, fork = repos
    git(fork, "fetch", "-q", str(nous), "main")
    return sync.try_merge(fork, git(fork, "rev-parse", "FETCH_HEAD"), tmp_path / "merge.json")


def test_nothing_new_is_a_noop(repos, tmp_path):
    assert merge(repos, tmp_path)["status"] == "noop"


def test_a_clean_merge_keeps_nous_as_a_parent_and_names_what_a_reviewer_must_see(repos, tmp_path):
    cutoff = commit(repos[0], {"evil.pth": "x\n", ".github/workflows/ci.yaml": "on: pull_request\n",
                               ".github/workflows/docker.yml": "on: push\n"})
    result = merge(repos, tmp_path)
    assert (result["status"], result["commits"], result["needs_ci_reviewed"]) == ("ready", 1, ["evil.pth"])
    assert result["fork_copies_to_review"] == [".github/workflows/ci.yaml", ".github/workflows/docker.yml"]
    assert git(repos[1], "rev-parse", "HEAD^2") == cutoff
    assert "ci-reviewed" in sync.pr_body(result, "url")


def test_a_conflict_pushes_nothing_and_leaves_the_tree_clean(repos, tmp_path):
    commit(repos[0], {"core.py": "nous\n", SURFACE: "1\n"})
    base = commit(repos[1], {"core.py": "fork\n", SURFACE: "2\n"})
    result = merge(repos, tmp_path)
    assert (result["status"], result["conflict_files"]) == ("conflicts", ["core.py"])
    assert git(repos[1], "rev-parse", "HEAD") == base and not git(repos[1], "status", "--porcelain")


def test_a_new_nous_workflow_stops_the_sync_unless_the_fork_lists_it(repos, tmp_path):
    commit(repos[0], {".github/workflows/brand-new.yml": "on: push\n", ".github/workflows/nix.yml": "on: push\n"})
    result = merge(repos, tmp_path)
    assert (result["status"], result["new_workflows"]) == ("new_workflow", ["brand-new.yml"])


@pytest.mark.parametrize("theirs", ["1\n", None])
def test_a_snapshot_conflict_takes_nous_and_needs_a_render(repos, tmp_path, theirs):
    commit(repos[0], {SURFACE: theirs})
    commit(repos[1], {SURFACE: "2\n"})
    assert merge(repos, tmp_path)["status"] == "ready"
    path = repos[1] / SURFACE
    assert (path.read_text(encoding="utf-8") if path.exists() else None) == theirs
    failed = sync.render(repos[1], tmp_path / "merge.json", "")
    assert (failed["status"], failed["conflict_files"]) == ("conflicts", [SURFACE])


def test_the_render_is_amended_into_the_merge_commit(repos, tmp_path):
    commit(repos[0], {"core.py": "b\n", "scripts/ci/prompt_surface.py": ""})
    before = merge(repos, tmp_path)["head"]
    fake = tmp_path / "python"
    fake.write_text(f"#!/bin/sh\necho 9 > {SURFACE}\n", encoding="utf-8")
    fake.chmod(0o755)
    after = sync.render(repos[1], tmp_path / "merge.json", str(fake))
    assert after["status"] == "ready" and after["head"] == git(repos[1], "rev-parse", "HEAD") != before
    assert len(git(repos[1], "log", "-1", "--format=%P").split()) == 2
    assert git(repos[1], "show", f"HEAD:{SURFACE}") == "9"


@pytest.mark.parametrize("text, starts", [
    (TAGGED, True), ("on: push\n", True), ("on: [push, create]\n", True), ("on: {push: }\n", True),
    ("on:\n  push:\n    branches: [main]\n", False), ("on: workflow_dispatch\n", False),
    ("on:\n  push:\n    branches: [main]\n    tags-ignore: [x]\n", True),
])
def test_which_workflows_a_tag_push_starts(text, starts):
    assert sync.starts_on_tag(text) is starts


def test_release_tags_are_copied_once_never_moved_and_held_when_they_would_start_a_workflow(repos, tmp_path):
    nous, fork = repos
    origin = tmp_path / "origin.git"
    git(tmp_path, "clone", "-q", "--bare", str(fork), str(origin))
    git(fork, "remote", "set-url", "origin", str(origin))
    git(nous, "rm", "-q", ".github/workflows/old.yml")
    commit(nous, {"a": "1"})
    for name in ("v1.0.0", "v1.0.1-rc1"):
        git(nous, "tag", "-am", name, name)
    commit(nous, {"a": "2", ".github/workflows/release.yml": TAGGED})
    git(nous, "tag", "v1.1.0")
    git(fork, "fetch", "-q", "--no-tags", str(nous), "main")
    cutoff = git(fork, "rev-parse", "FETCH_HEAD")
    commit(nous, {"a": "3"})
    git(nous, "tag", "v2.0.0")  # after the cutoff

    def copy(disabled=frozenset(), dry_run=False):
        return sync.copy_tags(fork, str(nous), ["HEAD", cutoff], disabled, dry_run, tmp_path / "tags.json")

    assert copy(dry_run=True)["copied"] == [] and sync.release_tags(fork, "origin") == {}
    first = copy()
    assert (first["status"], first["copied"], first["unsafe"]) == ("held", ["v1.0.0"], {"v1.1.0": ["release.yml"]})
    git(nous, "tag", "-f", "v1.0.0", "HEAD")
    second = copy(disabled={"release.yml"})
    assert (second["status"], second["copied"], second["differs"]) == ("copied", ["v1.1.0"], ["v1.0.0"])


@pytest.mark.parametrize("readings, status", [
    (["pending", "ejected", "queued", OSError, "merged"], "merged"),
    (["pending", "red"], "ci_red"),
    (["ejected", "ejected"], "merge_timeout"),
    (["closed"], "error"),
    (["queued"] * 9, "merge_timeout"),
    (["pending"] * 9, "ci_timeout"),
])
def test_waiting_for_the_pull_request_to_land(monkeypatch, tmp_path, readings, status):
    clock, feed = [0.0], iter(readings)

    def landing(*_):
        value = next(feed)
        if value is OSError:
            raise subprocess.CalledProcessError(1, "gh", stderr="HTTP 502")
        return value

    monkeypatch.setattr(sync, "landing", landing)
    result = sync.wait("o/r", 7, "sha", 9, tmp_path / "w.json", now=lambda: clock[0],
                       sleep=lambda s: clock.__setitem__(0, clock[0] + s))
    assert result["status"] == status


@pytest.mark.parametrize("files, status, red", [
    ({"merge": "noop", "tags": "none"}, "noop", 0),
    ({"merge": "ready", "plugins": "plugin_imports_ok", "tags": "copied", "publish": "merged"}, "merged", 0),
    ({"merge": "ready", "plugins": "plugin_imports_ok", "tags": "held", "publish": "merged"}, "merged", 1),
    ({"merge": "ready", "plugins": "plugin_imports_ok", "publish": "merged"}, "merged", 1),
    ({"merge": "ready", "plugins": "plugin_imports_ok", "tags": "none"}, "error", 1),
    ({"merge": "ready", "plugins": "plugin_imports_red", "tags": "none"}, "plugin_imports_red", 1),
    ({"merge": "conflicts", "tags": "none"}, "conflicts", 1),
    ({}, "error", 1),
])
def test_only_a_result_that_needs_nobody_is_green(tmp_path, files, status, red):
    for name, value in files.items():
        (tmp_path / f"{name}.json").write_text(json.dumps({"status": value}), encoding="utf-8")
    assert sync.report(tmp_path, "url", tmp_path / "result.json", tmp_path / "summary.md") == red
    assert json.loads((tmp_path / "result.json").read_text(encoding="utf-8"))["status"] == status
