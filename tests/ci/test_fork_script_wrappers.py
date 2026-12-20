"""Fork-only: the fork's own entry points for Nous scripts (scripts/ci/fork_ci_copies.json).

The fork never edits a Nous script in place. Where it needs different behaviour it runs a
fork-only wrapper that calls the Nous script, so a Nous sync never conflicts in ``scripts/``.
These tests hold each wrapper to the one thing it adds, and Fork CI to calling the wrappers.
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

from scripts.ci import fork_lint_baseline, fork_slice_files
from scripts.code_health import fork_allow

ROOT = Path(__file__).resolve().parents[2]
REGISTRY = json.loads((ROOT / "scripts/ci/fork_ci_copies.json").read_text(encoding="utf-8"))
WRAPPERS = REGISTRY["wrappers"]


def _text(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8-sig")


def _load(rel: str, name: str):
    loader = SourceFileLoader(name, str(ROOT / rel))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses resolve the module by name
    loader.exec_module(module)
    return module


def test_every_pair_names_existing_files_and_a_fork_only_wrapper():
    assert WRAPPERS and REGISTRY["test_copies"]
    for upstream, forks in WRAPPERS.items():
        assert (ROOT / upstream).is_file(), upstream
        assert "fork_" not in Path(upstream).name
        for wrapper in forks:
            assert (ROOT / wrapper).is_file(), wrapper
            assert Path(wrapper).name.startswith("fork_"), wrapper
            assert Path(upstream).stem in _text(wrapper), f"{wrapper} never names {upstream}"
    for upstream, copy in REGISTRY["test_copies"].items():
        assert (ROOT / upstream).is_file() and (ROOT / copy).is_file()
        assert Path(copy).name.startswith("test_fork_") and not Path(upstream).name.startswith("test_fork_")


@pytest.mark.parametrize("rel,runs,never", [
    (".github/workflows/fork-lint.yml", "python scripts/fork_check --only health --base HEAD^1",
     "python scripts/check --only health"),
    (".github/workflows/fork-lint.yml", "python scripts/ci/fork_lint_baseline.py diff", "python scripts/ci/lint_baseline.py diff"),
    (".github/workflows/fork-repo-guards.yml", "python3 scripts/ci/fork_check_contributor_emails.py",
     "python3 scripts/ci/check_contributor_emails.py"),
    (".github/workflows/fork-repo-guards.yml", "scripts/fork_generate_pwa_icons.py", "\0"),
    (".github/actions/fork-detect-changes/action.yml", "python3 -m scripts.ci.fork_classify_changes",
     "python3 -m scripts.ci.classify_changes"),
    (".github/workflows/fork-tests.yml", "scripts/ci/fork_slice_files.py --slice", "--slice-by-durations"),
])
def test_fork_ci_runs_the_wrapper_not_the_nous_entry_point(rel, runs, never):
    text = _text(rel)
    assert runs in text
    assert never not in text


# -- scripts/fork_check ------------------------------------------------------------------


@pytest.fixture(scope="module")
def fork_check():
    return _load("scripts/fork_check", "fork_check_under_test")


def test_fork_check_points_health_and_ty_at_the_fork_entries_and_nothing_else(fork_check, monkeypatch):
    monkeypatch.setattr(fork_check, "_upstream_ref", lambda: "refs/remotes/upstream/main")
    names = ["shebangs", "blob-size", "ty", "health"]
    nous = fork_check._nous_jobs(names, "BASE", None)
    ours = fork_check._jobs(names, "BASE", None)
    assert ours["health"].argv == [sys.executable, "-m", "scripts.code_health.fork_cli", "--base", "BASE",
                                   "--inherited-upstream", "refs/remotes/upstream/main"]
    assert ours["ty"].argv == [sys.executable, "scripts/ci/fork_lint_baseline.py", "ty-gate", "--base", "BASE"]
    for name in ("shebangs", "blob-size"):
        assert ours[name].argv == nous[name].argv


def test_fork_check_trusts_nous_only_with_a_base_and_a_fetched_tip(fork_check, monkeypatch):
    monkeypatch.setattr(fork_check, "_upstream_ref", lambda: "refs/remotes/upstream/main")
    assert "--inherited-upstream" not in fork_check._jobs(["health"], None, None)["health"].argv
    monkeypatch.setattr(fork_check, "_upstream_ref", lambda: None)
    assert "--inherited-upstream" not in fork_check._jobs(["health"], "BASE", None)["health"].argv


def test_fork_check_never_fetches_nous_outside_the_fork_repository(fork_check, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_REPOSITORY", "someone/else")
    monkeypatch.setattr(fork_check.subprocess, "run", lambda *a, **k: pytest.fail("fetched"))
    assert fork_check._upstream_ref() is None


def test_fork_check_fails_when_nous_stops_building_the_job_it_rewrites(fork_check, monkeypatch):
    job = fork_check.upstream._Job([sys.executable, "-m", "scripts.somewhere_else"])
    monkeypatch.setattr(fork_check, "_nous_jobs", lambda *a, **k: {"health": job})
    with pytest.raises(RuntimeError, match="fork_check"):
        fork_check._jobs(["health"], None, None)


def test_fork_check_takes_nous_arguments(fork_check, capsys):
    with pytest.raises(SystemExit) as stop:
        fork_check.main(["--only", "no-such-check"])
    assert stop.value.code == 2
    assert "health" in capsys.readouterr().err


# -- scripts/ci/fork_lint_baseline.py ----------------------------------------------------


def test_lint_wrapper_drops_grandfathered_ty_errors_from_both_reports_only(monkeypatch):
    path, rule, message = min(fork_allow.TY_GRANDFATHERED)
    carried = {"check_name": rule, "description": f"{rule}: {message}", "location": {"path": path}}
    house = {"check_name": rule, "description": f"{rule}: {message}", "location": {"path": "house/new.py"}}
    seen = {}
    monkeypatch.setattr(fork_lint_baseline, "_nous_write_and_run_diff",
                        lambda repo, out_dir, **reports: seen.update(reports) or (0, out_dir, out_dir))
    report = json.dumps([carried, house])
    fork_lint_baseline._write_and_run_diff(ROOT, ROOT, head_ruff="[1]", head_ty=report, base_ruff="[2]",
                                           base_ty=report, renames={}, line_map={}, base_ref="b", head_ref="h")
    assert json.loads(seen["head_ty"]) == [house] and json.loads(seen["base_ty"]) == [house]
    assert (seen["head_ruff"], seen["base_ruff"], seen["base_ref"], seen["head_ref"]) == ("[1]", "[2]", "b", "h")


def test_lint_wrapper_installs_itself_and_runs_nous_commands(monkeypatch, capsys):
    upstream = fork_lint_baseline.upstream
    monkeypatch.setattr(upstream, "_write_and_run_diff", upstream._write_and_run_diff)  # restored after
    assert fork_lint_baseline.main(["ty-pin"]) == 0
    assert capsys.readouterr().out.startswith("ty==")
    assert upstream._write_and_run_diff is fork_lint_baseline._write_and_run_diff


# -- scripts/ci/fork_slice_files.py ------------------------------------------------------


def _suite(monkeypatch, tmp_path, cache):
    files = [tmp_path / name for name in cache]
    monkeypatch.setattr(fork_slice_files.runner, "_discover_files", lambda roots: list(files))
    monkeypatch.setattr(fork_slice_files.runner, "_load_durations", lambda root: dict(cache))
    return files


def test_timed_slices_cover_every_file_once_and_balance_on_one_shared_cache(monkeypatch, tmp_path):
    """CI pins one immutable duration cache per run; timed slices must still cover every file once."""
    # Heavy files clustered at the front: count-based slicing piles them together.
    cache = {f"tests/t_{i:03d}.py": (100.0 if i < 6 else 1.0) for i in range(60)}
    files = _suite(monkeypatch, tmp_path, cache)
    slices = [fork_slice_files.slice_files(i, 3, tmp_path) for i in (1, 2, 3)]
    assert sorted(f for s in slices for f in s) == sorted(files)
    totals = [sum(cache[f.relative_to(tmp_path).as_posix()] for f in s) for s in slices]
    assert max(totals) - min(totals) <= 2.0


def test_timed_slice_is_the_partition_nous_lpt_makes_from_the_same_cache(monkeypatch, tmp_path):
    cache = {f"tests/t_{i:03d}.py": float(1 + (i * 37) % 23) for i in range(40)}
    files = _suite(monkeypatch, tmp_path, cache)
    runner = fork_slice_files.runner
    expected = runner._compute_lpt_slices(sorted(files), 4, cache, tmp_path)
    assert [fork_slice_files.slice_files(i, 4, tmp_path) for i in (1, 2, 3, 4)] == expected


@pytest.mark.parametrize("spec", ["0/3", "4/3", "x", "1"])
def test_slice_cli_rejects_a_bad_slice_before_listing_anything(spec, capsys):
    assert fork_slice_files.main(["--slice", spec]) == 2
    assert capsys.readouterr().out == ""


def test_slice_cli_prints_a_list_the_runner_accepts(tmp_path):
    out = subprocess.run([sys.executable, str(ROOT / "scripts/ci/fork_slice_files.py"), "--slice", "1/400"],
                         cwd=ROOT, capture_output=True, text=True, timeout=120, check=True).stdout
    listed = out.splitlines()
    assert listed and all((ROOT / rel).is_file() and rel.startswith("tests/") for rel in listed)
    spec = tmp_path / "files.txt"
    spec.write_text(out, encoding="utf-8")
    assert fork_slice_files.runner._read_files_from(str(spec)) == listed


# -- scripts/fork_audit_pr_attribution.py ------------------------------------------------


def test_attribution_audit_reads_only_the_branch_own_commits(monkeypatch):
    audit = _load("scripts/fork_audit_pr_attribution.py", "fork_audit_under_test")
    calls = []

    def run(*args, check=True):
        calls.append(args)
        return "base" if args[1] == "merge-base" else "a@example.com\nA@example.com\n\na@example.com"

    monkeypatch.setattr(audit.upstream, "run", run)
    assert audit.new_emails() == ["A@example.com", "a@example.com"]
    assert "--first-parent" in calls[-1] and "base..HEAD" in calls[-1]


# -- scripts/fork_generate_pwa_icons.py --------------------------------------------------


def test_webapp_install_icons_are_the_fork_targets_and_not_nous_targets():
    pytest.importorskip("PIL")
    pytest.importorskip("resvg_py")
    pytest.importorskip("defusedxml")
    pwa = _load("scripts/fork_generate_pwa_icons.py", "fork_pwa_icons_under_test")
    manifest = json.loads(_text("apps/desktop/public/manifest.webmanifest"))
    ours = {rel for rel, _kind, _size in pwa.TARGETS}
    assert ours == {f"apps/desktop/public/{icon['src']}" for icon in manifest["icons"]}
    assert {icon["sizes"] for icon in manifest["icons"]} == {f"{size}x{size}" for _rel, _kind, size in pwa.TARGETS}
    # If Nous starts generating them, this script is redundant: delete it and its CI step.
    assert not ours & {rel for rel, _kind, _arg in pwa._generator().TARGETS}


def test_committed_webapp_install_icons_pass_the_check():
    pytest.importorskip("PIL")
    pytest.importorskip("resvg_py")
    pytest.importorskip("defusedxml")
    run = subprocess.run([sys.executable, "-I", str(ROOT / "scripts/fork_generate_pwa_icons.py"), "--check"],
                         cwd=ROOT, capture_output=True, text=True, timeout=300, check=False)
    assert run.returncode == 0, run.stdout + run.stderr
