"""Behavior contracts for CI orchestration policy."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "ci_policy.py"
_spec = importlib.util.spec_from_file_location("ci_policy", _PATH)
if _spec is None or _spec.loader is None:
    raise ImportError("Failed to load ci_policy.py")
_mod = importlib.util.module_from_spec(_spec)
sys.modules["ci_policy"] = _mod
_spec.loader.exec_module(_mod)


@pytest.mark.parametrize(
    ("event_name", "repository", "ref", "expected"),
    [
        ("pull_request", "switchroom/hermes-agent", "refs/pull/1/merge", True),
        ("pull_request", "NousResearch/hermes-agent", "refs/pull/1/merge", True),
        ("push", "switchroom/hermes-agent", "refs/heads/main", True),
        ("push", "switchroom/hermes-agent", "refs/heads/feature", False),
        ("push", "NousResearch/hermes-agent", "refs/heads/main", False),
        ("workflow_dispatch", "switchroom/hermes-agent", "refs/heads/main", False),
    ],
)
def test_cancel_in_progress_preserves_upstream_pushes(
    event_name: str, repository: str, ref: str, expected: bool
) -> None:
    assert _mod.should_cancel_in_progress(event_name, repository, ref) is expected


@pytest.mark.parametrize(
    ("needs", "selected", "expected_failed"),
    [
        ({}, {}, ["selected_jobs"]),
        ({"tests": {"result": "success"}}, {"tests": True, "lint": True}, ["lint"]),
        ({"tests": {"result": "skipped"}}, {"tests": True}, ["tests"]),
        ({"tests": {"result": "skipped"}}, {"tests": False}, []),
        ({}, {"tests": False}, ["tests"]),
        ({"tests": {"result": "cancelled"}}, {"tests": False}, ["tests"]),
        ({"tests": {"result": "failure"}}, {"tests": True}, ["tests"]),
        ({"tests": {}}, {"tests": True}, ["tests"]),
        ({"tests": {"result": "skipped"}}, {"tests": "false"}, ["selected_jobs"]),
        ({"tests": {"result": "success"}, "unknown": {"result": "skipped"}},
         {"tests": True}, ["unknown"]),
    ],
)
def test_evaluate_needs_requires_selected_success_and_explicit_non_applicability(
    needs: dict[str, dict[str, str]],
    selected: dict[str, bool],
    expected_failed: list[str],
) -> None:
    assert _mod.evaluate_needs(needs, selected).failed == expected_failed


def test_frontend_only_requires_code_health_but_not_python_tests() -> None:
    selected = _mod.selected_jobs(
        {"frontend": "true", "python": "false"}, _mod.FORK, "pull_request"
    )
    assert selected["lint"] is True
    assert selected["tests"] is False
    assert _mod.evaluate_needs({"lint": {"result": "skipped"}}, {"lint": selected["lint"]}).failed == ["lint"]


def test_selection_uses_boolean_values_and_fork_scope() -> None:
    lanes = {
        key: "false"
        for key in (
            "python",
            "python_prod",
            "frontend",
            "os_tests",
            "installer",
            "bootstrap",
            "uv_lock",
            "ci_review",
            "mcp_catalog",
            "scan",
            "deps",
            "npm_lock",
            "docker_meta",
            "rust",
            "site",
        )
    }
    selected = _mod.selected_jobs(lanes, "switchroom/hermes-agent", "pull_request")
    assert selected["tests"] is False
    assert selected["tests-os"] is False
    assert selected["installer-tests"] is False
    assert selected["repo-guards"] is True
    lanes["python"] = "true"
    lanes["os_tests"] = "true"
    assert (
        _mod.selected_jobs(lanes, "switchroom/hermes-agent", "pull_request")[
            "tests-os"
        ]
        is False
    )


@pytest.mark.parametrize("repository", ["switchroom/hermes-agent", "NousResearch/hermes-agent"])
@pytest.mark.parametrize("event", ["pull_request", "push"])
@pytest.mark.parametrize("release", [False, True])
@pytest.mark.parametrize("catalog", [False, True])
def test_catalog_lane_uses_shared_selection(repository, event, release, catalog) -> None:
    selected = _mod.selected_jobs(
        {"catalog": str(catalog).lower()}, repository, event, release=release)
    assert selected.get("catalog-tests") is catalog
    assert _mod.image_selected_jobs(selected).get("catalog-tests") is catalog
    import yaml

    jobs = yaml.safe_load((_PATH.parents[2] / ".github/workflows/fork-ci.yml").read_text(encoding="utf-8-sig"))["jobs"]
    assert jobs["catalog-tests"]["if"] == "${{ fromJSON(needs.detect.outputs.selected_jobs)['catalog-tests'] }}"


@pytest.mark.parametrize("catalog", [False, True])
@pytest.mark.parametrize("image", [False, True])
@pytest.mark.parametrize("result", ["success", "skipped", "failure", "cancelled", "missing", None])
def test_catalog_gate_requires_explicit_applicable_result(catalog, image, result) -> None:
    selected = _mod.selected_jobs(
        {"catalog": str(catalog).lower()}, "switchroom/hermes-agent", "push")
    if image:
        selected = _mod.image_selected_jobs(selected)
    needs = {name: {"result": "success" if required else "skipped"}
             for name, required in selected.items()}
    if result is not None:
        needs["catalog-tests"] = {"result": result}
    else:
        needs.pop("catalog-tests", None)
    expected = [] if result == "success" or (not catalog and result == "skipped") else ["catalog-tests"]
    assert _mod.evaluate_needs(needs, selected).failed == expected


def test_selection_covers_each_orchestrator_prerequisite() -> None:
    yaml = pytest.importorskip("hermes_yaml")
    workflow = yaml.safe_load(
        (_PATH.parents[2] / ".github/workflows/fork-ci.yml").read_text()
    )
    jobs = workflow["jobs"]
    expected = set(jobs) - {"all-checks-pass", "image-checks-pass"}
    selected = _mod.selected_jobs({}, "switchroom/hermes-agent", "pull_request")
    assert set(selected) == expected == set(jobs["all-checks-pass"]["needs"])


def test_image_gate_keeps_runtime_failures_and_excludes_only_other_surfaces() -> None:
    import yaml

    jobs = yaml.safe_load((_PATH.parents[2] / ".github/workflows/fork-ci.yml").read_text())["jobs"]
    selected = {name: True for name in jobs["all-checks-pass"]["needs"]}
    image = _mod.image_selected_jobs(selected)
    assert set(image) == set(jobs["image-checks-pass"]["needs"])
    assert set(selected) - set(image) == {
        "native-install-tests",
        "tests-os", "installer-tests", "rust-tests", "bootstrap-installer",
        "e2e-desktop-core", "e2e-desktop-update", "docs-site",
    }
    assert image["repo-guards"] is True
    needs = {name: {"result": "success"} for name in image}
    assert not _mod.evaluate_needs(needs, image).failed
    for name in image:
        for result in ("failure", "cancelled", "skipped", "missing"):
            broken = {**needs, name: {"result": result}}
            assert _mod.evaluate_needs(broken, image).failed == [name]
    # New lanes are required unless explicitly classified as another surface.
    expanded = _mod.image_selected_jobs({**selected, "new-runtime-check": True})
    assert _mod.evaluate_needs(needs, expanded).failed == ["new-runtime-check"]


def test_upgrade_applicability_reaches_real_upgrade_suite() -> None:
    yaml = pytest.importorskip("hermes_yaml")
    ci = yaml.safe_load((_PATH.parents[2] / ".github/workflows/fork-ci.yml").read_text())
    tests = yaml.safe_load(
        (_PATH.parents[2] / ".github/workflows/fork-tests.yml").read_text()
    )
    assert (
        ci["jobs"]["tests"]["with"]["upgrade"]
        == "${{ github.repository != 'switchroom/hermes-agent' && needs.detect.outputs.upgrade == 'true' }}"
    )
    assert (
        ci["jobs"]["tests"]["with"]["e2e"]
        == "${{ github.repository != 'switchroom/hermes-agent' && needs.detect.outputs.e2e == 'true' }}"
    )
    assert tests[True]["workflow_call"]["inputs"]["upgrade"]["default"] is True
    assert tests["jobs"]["e2e-upgrade-plan"]["if"] == "inputs.upgrade"
    assert tests["jobs"]["e2e-upgrade"]["if"] == "inputs.upgrade"
    # No duplicate units/E2E in the native call; both partitions are required
    # for ordinary fork source merges, while releases retain the combined run.
    native = ci["jobs"]["native-install-tests"]
    assert native["with"] == {"commit": "${{ inputs.commit }}", "unit": False, "e2e": False, "upgrade": True, "upgrade_partition": "native"}
    assert native["if"] == "${{ fromJSON(needs.detect.outputs.selected_jobs).native-install-tests }}"
    assert ci["jobs"]["tests"]["with"]["upgrade_partition"] == "${{ github.repository == 'switchroom/hermes-agent' && inputs.release != true && 'runtime' || 'all' }}"
    assert tests[True]["workflow_call"]["inputs"]["unit"]["default"] is True
    assert tests[True]["workflow_call"]["inputs"]["upgrade_partition"]["default"] == "all"
    assert tests["jobs"]["test"]["if"] == "inputs.unit"
    assert "inputs.upgrade_partition" in tests["concurrency"]["group"]
    lanes = {"python": "true", "upgrade": "true"}
    for repo, release, expected in (("switchroom/hermes-agent", False, False),
                                    ("switchroom/hermes-agent", True, False),
                                    ("NousResearch/hermes-agent", False, False)):
        selected = _mod.selected_jobs(lanes, repo, "push", release=release)
        assert selected["native-install-tests"] is expected
        needs = {name: {"result": "success" if required else "skipped"} for name, required in selected.items()}
        assert not _mod.evaluate_needs(needs, selected).failed
        if expected:
            needs["native-install-tests"]["result"] = "failure"
            assert _mod.evaluate_needs(needs, selected).failed == ["native-install-tests"]


@pytest.mark.parametrize("image", [False, True])
@pytest.mark.parametrize("result", ["success", "skipped", "failure", "cancelled", None])
def test_review_label_gate_uses_critical_finding_result(image, result) -> None:
    needs = {} if result is None else {"review-labels": {"result": result}}
    selected = {"review-labels": False}
    if image:
        selected = _mod.image_selected_jobs(selected)
    expected = [] if result in {"success", "skipped"} else ["review-labels"]
    assert _mod.evaluate_needs(needs, selected).failed == expected
    critical_expected = [] if result == "success" else ["review-labels"]
    assert _mod.evaluate_needs(needs, selected, critical_findings=True).failed == critical_expected


def test_critical_findings_require_review_even_when_selection_omits_it() -> None:
    needs = {"repo-guards": {"result": "success"}}
    assert _mod.evaluate_needs(needs, {"repo-guards": True}, critical_findings=True).failed == [
        "review-labels"
    ]


@pytest.mark.parametrize("repository", [_mod.FORK, "NousResearch/hermes-agent"])
@pytest.mark.parametrize("event", ["pull_request", "push"])
@pytest.mark.parametrize("release", [False, True])
def test_repo_guards_are_always_selected_for_source_and_image(repository, event, release) -> None:
    selected = _mod.selected_jobs({}, repository, event, release=release)
    assert selected["repo-guards"] is True
    assert _mod.image_selected_jobs(selected)["repo-guards"] is True


@pytest.mark.parametrize("image", [False, True])
@pytest.mark.parametrize("result", ["success", "skipped", "failure", "cancelled", "missing", None])
def test_repo_guards_fail_closed_when_missing_or_skipped(image, result) -> None:
    selected = _mod.selected_jobs({}, _mod.FORK, "pull_request")
    if image:
        selected = _mod.image_selected_jobs(selected)
    needs = {name: {"result": "success" if required else "skipped"}
             for name, required in selected.items()}
    if result is None:
        needs.pop("repo-guards", None)
    else:
        needs["repo-guards"] = {"result": result}
    expected = [] if result == "success" else ["repo-guards"]
    assert _mod.evaluate_needs(needs, selected).failed == expected


@pytest.mark.parametrize(
    ("lanes", "expected"),
    [({}, False), ({"python": "true"}, False), ({"frontend": "true"}, False),
     ({"uv_lock": "true"}, True), ({"npm_lock": "true"}, True), ({"deps": "true"}, True)],
)
def test_fork_osv_scanner_remains_dependency_scoped(lanes, expected) -> None:
    selected = _mod.selected_jobs(lanes, _mod.FORK, "pull_request")
    assert selected["osv-scanner"] is expected
    assert _mod.image_selected_jobs(selected)["osv-scanner"] is expected


def test_both_gates_consume_consolidated_critical_findings() -> None:
    yaml = pytest.importorskip("hermes_yaml")
    jobs = yaml.safe_load((_PATH.parents[2] / ".github/workflows/fork-ci.yml").read_text())["jobs"]
    for name in ("all-checks-pass", "image-checks-pass"):
        gate_steps = [step for step in jobs[name]["steps"]
                      if "CRITICAL_FINDINGS" in step.get("env", {})]
        assert len(gate_steps) == 1
        assert gate_steps[0]["env"]["CRITICAL_FINDINGS"] == "${{ needs.repo-guards.outputs.critical_findings }}"


def test_policy_file_runs_as_the_aggregate_job_entrypoint(tmp_path: Path) -> None:
    """The checkout-provided script writes the output consumed by the workflow job."""
    output_path = tmp_path / "github-output"
    result = subprocess.run(
        [sys.executable, str(_PATH)],
        input=json.dumps({"tests": {"result": "success"}}),
        text=True,
        capture_output=True,
        env={
            **os.environ,
            "GITHUB_OUTPUT": str(output_path),
            "SELECTED_JOBS": '{"tests":true}',
        },
        check=True,
    )

    assert "All selected checks passed" in result.stdout
    assert output_path.read_text(encoding="utf-8") == 'needs-json={"tests":"success"}\n'


@pytest.mark.parametrize("image", [False, True])
def test_aggregate_entrypoint_refuses_skipped_review_for_critical_findings(image) -> None:
    result = subprocess.run(
        [sys.executable, str(_PATH), *(["--image"] if image else [])],
        input=json.dumps({"repo-guards": {"result": "success"},
                          "review-labels": {"result": "skipped"}}),
        text=True,
        capture_output=True,
        env={**os.environ, "SELECTED_JOBS": '{"repo-guards":true,"review-labels":false}',
             "CRITICAL_FINDINGS": "true"},
        check=False,
    )
    assert result.returncode == 1
    assert "job(s) did not pass: review-labels" in result.stdout


def test_fork_sync_does_not_select_unshipped_surfaces() -> None:
    lanes = {key: "true" for key in (
        "python", "python_prod", "frontend", "os_tests", "installer", "bootstrap",
        "rust", "site", "upgrade", "e2e", "e2e_upgrade",
        "uv_lock", "npm_lock", "scan", "deps", "docker_meta", "ci_review",
    )}
    selected = _mod.selected_jobs(lanes, "switchroom/hermes-agent", "push", release=True)
    for job in (
        "native-install-tests", "tests-os", "installer-tests", "rust-tests",
        "bootstrap-installer", "e2e-desktop-core", "e2e-desktop-update",
        "docs-site",
    ):
        assert selected[job] is False
    assert selected["tests"] is True
    assert selected["lint"] is True
    assert selected["js-tests"] is True
    assert selected["repo-guards"] is True


def test_disabled_upstream_workflows_are_not_fork_selected_calls() -> None:
    yaml = pytest.importorskip("hermes_yaml")
    root = _PATH.parents[2]
    disabled = {
        line.split("#", 1)[0].strip()
        for line in (root / "scripts/ci/fork_disabled_workflows.txt").read_text().splitlines()
        if line.split("#", 1)[0].strip()
    }
    jobs = yaml.safe_load((root / ".github/workflows/fork-ci.yml").read_text())["jobs"]
    lanes = {key: "true" for key in ("python", "frontend", "uv_lock", "npm_lock", "scan", "deps", "docker_meta", "ci_review")}
    selected = _mod.selected_jobs(lanes, "switchroom/hermes-agent", "pull_request")
    called = set()
    for name, job in jobs.items():
        if not selected.get(name):
            continue
        uses = job.get("uses") or ""
        if uses.startswith("./.github/workflows/"):
            called.add(uses.rsplit("/", 1)[-1])
    assert not (disabled & called)


def test_workflow_selection_output_is_boolean_json(tmp_path: Path) -> None:
    output_path = tmp_path / "selected"
    result = subprocess.run(
        [sys.executable, str(_PATH), "--select"],
        capture_output=True,
        text=True,
        check=True,
        env={
            **os.environ,
            "GITHUB_OUTPUT": str(output_path),
            "LANES": '{"python":"false","python_prod":"true","frontend":"false","upgrade":"false"}',
            "REPO": "switchroom/hermes-agent",
            "EVENT_NAME": "pull_request",
        },
    )
    line = output_path.read_text().strip()
    assert result.stdout.strip() == line
    selected = json.loads(line.removeprefix("selected_jobs="))
    assert selected["tests"] is False
    assert selected["e2e-desktop-core"] is False
    assert selected["e2e-desktop-update"] is False
    assert selected["native-install-tests"] is False
    assert selected["tests-os"] is False


@pytest.mark.parametrize(
    ("repository", "head", "expected"),
    [
        (_mod.FORK, _mod.FORK, False),  # same-repo: APPROVE review + green CI, no label
        (_mod.FORK, "someone/hermes-agent", True),  # cross-repo fork PR keeps the label
        (_mod.FORK, "", True),  # unknown head fails closed
        ("NousResearch/hermes-agent", "NousResearch/hermes-agent", True),  # upstream unchanged
    ],
)
def test_ci_review_label_applies_only_to_cross_repo_fork_prs(repository, head, expected) -> None:
    lanes = {"ci_review": "true", "mcp_catalog": "false", "ci_review_files": '[".github/workflows/x.yml"]'}
    assert _mod.selected_jobs(lanes, repository, "pull_request", head_repository=head)["review-labels"] is expected
    # The MCP catalog label is never scoped away.
    catalog = {"ci_review": "false", "mcp_catalog": "true"}
    assert _mod.selected_jobs(catalog, repository, "pull_request", head_repository=head)["review-labels"] is True
    assert _mod.selected_jobs(lanes, repository, "push", head_repository=head)["review-labels"] is False


def test_select_step_passes_the_pr_head_repository() -> None:
    import yaml

    jobs = yaml.safe_load((_PATH.parents[2] / ".github/workflows/fork-ci.yml").read_text(encoding="utf-8-sig"))["jobs"]
    step = next(s for s in jobs["detect"]["steps"] if s.get("id") == "select-jobs")
    assert step["env"]["HEAD_REPO"] == "${{ github.event.pull_request.head.repo.full_name }}"


@pytest.mark.parametrize(
    "files",
    [
        '["hermes_cli/evil.pth"]',  # .pth runs code at interpreter start, at any depth
        '[".github/workflows/x.yml", "__init__.pth"]',
        "",  # missing list fails closed
        "[]",  # classifier could not list the files (deletes, renames, cap, API failure)
        "not json",
        '{"a": 1}',
        "[1]",
    ],
)
def test_same_repo_pth_or_unknown_ci_review_files_keep_the_label(files) -> None:
    lanes = {"ci_review": "true", "mcp_catalog": "false", "ci_review_files": files}
    assert _mod.selected_jobs(lanes, _mod.FORK, "pull_request", head_repository=_mod.FORK)["review-labels"] is True


def test_critical_findings_keep_the_label_for_same_repo_prs() -> None:
    lanes = {"ci_review": "true", "mcp_catalog": "false", "ci_review_files": '[".github/workflows/x.yml"]'}
    selected = _mod.selected_jobs(lanes, _mod.FORK, "pull_request", head_repository=_mod.FORK)
    assert selected["review-labels"] is False
    summary = _mod.evaluate_needs(
        {name: {"result": "success"} for name in selected if name != "review-labels"}
        | {"review-labels": {"result": "skipped"}},
        selected,
        critical_findings=True,
    )
    assert "review-labels" in summary.failed


def test_unknown_file_list_keeps_the_label_for_same_repo_prs() -> None:
    import importlib

    classify = importlib.import_module("scripts.ci.fork_classify_changes").classify
    lanes = {k: str(v).lower() for k, v in classify([], fork=True).items()} | {"ci_review_files": "[]"}
    assert lanes["ci_review"] == "true"
    assert _mod.selected_jobs(lanes, _mod.FORK, "pull_request", head_repository=_mod.FORK)["review-labels"] is True


@pytest.mark.parametrize(
    ("files", "same_repo_label", "cross_repo_label"),
    [
        # A known file list with no CI-review file: no label, and every test lane still runs.
        (["scripts/ci/fork_nous_sync.py", "agent/foo.py"], False, False),
        # A workflow alongside it keeps the cross-repo label; same-repo stays exempt.
        (["scripts/ci/fork_nous_sync.py", ".github/workflows/x.yml"], False, True),
        # A .pth keeps the label for everyone.
        (["scripts/ci/fork_nous_sync.py", "evil.pth"], True, True),
    ],
)
def test_ci_script_edits_are_not_an_unknown_file_list(files, same_repo_label, cross_repo_label) -> None:
    import importlib

    classify = importlib.import_module("scripts.ci.fork_classify_changes").classify
    review_files = importlib.import_module("scripts.ci.fork_review_files").ci_review_files
    lanes = {k: str(v).lower() for k, v in classify(files, fork=True).items()}
    lanes["ci_review_files"] = json.dumps(review_files(files))
    assert lanes["python"] == "true" and lanes["os_tests"] == "true"

    def label(head: str) -> bool:
        return _mod.selected_jobs(lanes, _mod.FORK, "pull_request", head_repository=head)["review-labels"]

    assert label(_mod.FORK) is same_repo_label
    assert label("someone/hermes-agent") is cross_repo_label


@pytest.mark.parametrize(
    ("repository", "event", "expected"),
    [
        (_mod.FORK, "merge_group", True),
        (_mod.FORK, "push", True),
        (_mod.FORK, "schedule", True),
        (_mod.FORK, "workflow_dispatch", True),
        (_mod.FORK, "pull_request", False),
        ("NousResearch/hermes-agent", "merge_group", False),
        ("NousResearch/hermes-agent", "push", False),
    ],
)
def test_upstream_ancestry_guard_runs_where_fork_commits_land(repository, event, expected) -> None:
    selected = _mod.selected_jobs({}, repository, event)
    assert selected["upstream-ancestry"] is expected


def test_reused_main_push_still_checks_upstream_ancestry() -> None:
    selected = _mod.image_selected_jobs(_mod.selected_jobs({}, _mod.FORK, "push", reused=True))
    assert selected["upstream-ancestry"] is True
    needs = {name: {"result": "success" if on else "skipped"} for name, on in selected.items()}
    assert not _mod.evaluate_needs(needs, selected).failed
    needs["upstream-ancestry"] = {"result": "failure"}
    assert _mod.evaluate_needs(needs, selected).failed == ["upstream-ancestry"]
