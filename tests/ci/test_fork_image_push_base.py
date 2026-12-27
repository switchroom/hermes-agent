"""Fork Agent Image scopes a main push from the last published image, not the previous push.

#479 changed the image, its publish failed, and the next push (#480) changed only tests: scoped to
``github.event.before`` it skipped the build and #479 never shipped. These pin the replacement:
walk first parents to the newest ``sha-<commit>`` tag in GHCR, and fail open (rebuild) when the
lookup cannot be trusted.
"""

from __future__ import annotations

import importlib.util
import io
import sys
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import pytest

from tests.ci import _gha_expr as gha

yaml = pytest.importorskip("yaml")

ROOT = Path(__file__).resolve().parents[2]
ZERO = "0" * 40


def _load():
    path = ROOT / "scripts/ci/fork_image_push_base.py"
    spec = importlib.util.spec_from_file_location("fork_image_push_base", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["fork_image_push_base"] = module
    spec.loader.exec_module(module)
    return module


base_mod = _load()
push_mod_path = ROOT / "scripts/ci/push_changed_files.py"


def _chain(*shas: str):
    """First parents along main: shas[0] is the head, each next one its first parent."""
    parents = dict(zip(shas, list(shas[1:]) + [None]))
    return lambda sha: parents[sha]


def test_a_failed_publish_followed_by_a_test_only_push_scopes_from_the_last_published_image():
    # main: published P <- 479 (image change, publish failed) <- 480 (tests only, the push).
    published = {"sha-P"}
    base = base_mod.published_base("480", _chain("480", "479", "P"), published.__contains__, 10, stop=float("inf"))
    assert base == "P", "the range must include #479's unpublished change"


def test_a_published_parent_keeps_the_usual_one_commit_range():
    assert base_mod.published_base("H", _chain("H", "B", "A"), {"sha-B", "sha-A"}.__contains__, 10, float("inf")) == "B"


@pytest.mark.parametrize("why, chain, published, steps", [
    ("no published image within the limit", ("H", "C", "B", "A"), set(), 2),
    ("the root commit is reached", ("H", "A"), set(), 10),
])
def test_no_published_ancestor_fails_open(why, chain, published, steps):
    with pytest.raises(base_mod.LookupFailed):
        base_mod.published_base("H", _chain(*chain), published.__contains__, steps, float("inf"))


def test_a_failed_lookup_prints_the_zero_base_that_push_changed_files_treats_as_a_first_push(monkeypatch):
    def broken():
        raise base_mod.LookupFailed("registry token: HTTP 503")

    monkeypatch.setattr(base_mod, "registry_token", broken)
    monkeypatch.setenv("REPO", "switchroom/hermes-agent")
    monkeypatch.setenv("HEAD_SHA", "b" * 40)
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        assert base_mod.main([]) == 0
    assert out.getvalue() == f"base={ZERO}\n"
    assert "failing open" in err.getvalue()

    spec = importlib.util.spec_from_file_location("push_changed_files", push_mod_path)
    push = importlib.util.module_from_spec(spec)
    sys.modules["push_changed_files"] = push
    spec.loader.exec_module(push)
    with pytest.raises(push.FailOpen):
        push.changed_files(ZERO, "b" * 40, "false", lambda *_: {"status": "ahead", "files": []})


def _push_before(workflow_base: str | None) -> str:
    """PUSH_BEFORE as the detect action evaluates it on a push to main."""
    action = yaml.safe_load((ROOT / ".github/actions/fork-detect-changes/action.yml").read_text(encoding="utf-8"))
    expr = action["runs"]["steps"][0]["env"]["PUSH_BEFORE"]
    ctx = {"inputs": {"push-before": workflow_base or ""}, "github": {"event": {"before": "e" * 40}}}
    return gha.to_string(gha.evaluate(expr, ctx))


def test_the_image_workflow_passes_the_published_base_and_fork_ci_keeps_event_before():
    wf = yaml.safe_load((ROOT / ".github/workflows/fork-agent-image.yml").read_text(encoding="utf-8"))
    steps = wf["jobs"]["detect"]["steps"]
    lookup = next(s for s in steps if s.get("id") == "published")
    detect = next(s for s in steps if s.get("uses") == "./.github/actions/fork-detect-changes")
    assert steps.index(lookup) < steps.index(detect)
    assert "fork_image_push_base.py" in lookup["run"]
    assert gha.condition(lookup["if"], {"github": {"event_name": "push"}})
    assert not gha.condition(lookup["if"], {"github": {"event_name": "merge_group"}})
    assert detect["with"]["push-before"] == "${{ steps.published.outputs.base }}"

    assert _push_before("a" * 40) == "a" * 40
    assert _push_before(ZERO) == ZERO, "the fail-open base must not fall back to event.before"
    assert _push_before(None) == "e" * 40, "Fork CI passes no base and keeps the pushed range"


class _Response:
    def __init__(self, status: int):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _opener(status: int):
    def open_(request, timeout):
        if status >= 400:
            raise urllib.error.HTTPError(request.full_url, status, "x", {}, None)
        return _Response(status)
    return open_


def test_only_a_200_counts_as_published_and_only_a_404_as_not():
    assert base_mod.tag_exists("t", "sha-x", opener=_opener(200)) is True
    assert base_mod.tag_exists("t", "sha-x", opener=_opener(404)) is False
    for status in (401, 403, 429, 500, 503, 204):
        with pytest.raises(base_mod.LookupFailed):
            base_mod.tag_exists("t", "sha-x", opener=_opener(status))


def test_a_slow_walk_fails_open_inside_the_job_timeout():
    ticks = iter(range(0, 1000, 50))
    with pytest.raises(base_mod.LookupFailed, match="time budget"):
        base_mod.published_base("H", lambda sha: sha + "^", lambda tag: False, max_steps=40,
                                stop=120, clock=lambda: next(ticks))


def test_an_unexpected_crash_still_prints_the_fail_open_base(monkeypatch):
    def crash():
        raise AttributeError("'list' object has no attribute 'get'")

    monkeypatch.setattr(base_mod, "registry_token", crash)
    monkeypatch.setenv("REPO", "switchroom/hermes-agent")
    monkeypatch.setenv("HEAD_SHA", "b" * 40)
    out = io.StringIO()
    with redirect_stdout(out), redirect_stderr(io.StringIO()):
        assert base_mod.main([]) == 0
    assert out.getvalue() == f"base={ZERO}\n"


def _run_lookup_step(fake_python: str, tmp_path) -> str:
    """The workflow's lookup step, run with a stand-in for the script; returns what it outputs."""
    import os
    import subprocess

    wf = yaml.safe_load((ROOT / ".github/workflows/fork-agent-image.yml").read_text(encoding="utf-8"))
    step = next(s for s in wf["jobs"]["detect"]["steps"] if s.get("id") == "published")
    bin_dir, out = tmp_path / "bin", tmp_path / "github-output"
    bin_dir.mkdir()
    (bin_dir / "python3").write_text("#!/bin/sh\n" + fake_python + "\n")
    (bin_dir / "python3").chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ.get('PATH', '')}", "GITHUB_OUTPUT": str(out)}
    subprocess.run(["bash", "-e", "-c", step["run"]], cwd=ROOT, env=env, check=True, capture_output=True)
    return out.read_text()


@pytest.mark.parametrize("fake, expected", [
    ("echo base=" + "a" * 40, "base=" + "a" * 40 + "\n"),
    ("echo Traceback >&2; exit 1", f"base={ZERO}\n"),
    ("echo base=not-a-sha", f"base={ZERO}\n"),
])
def test_the_lookup_step_writes_a_verified_base_or_the_fail_open_one(fake, expected, tmp_path):
    assert _run_lookup_step(fake, tmp_path) == expected


@pytest.mark.parametrize("workflow", [".github/workflows/fork-ci.yml", ".github/workflows/fork-agent-image-cache.yml"])
def test_other_callers_keep_the_pushed_range(workflow):
    wf = yaml.safe_load((ROOT / workflow).read_text(encoding="utf-8"))
    uses = [s for job in wf["jobs"].values() for s in job.get("steps", [])
            if s.get("uses") == "./.github/actions/fork-detect-changes"]
    assert uses and all("push-before" not in (s.get("with") or {}) for s in uses)
