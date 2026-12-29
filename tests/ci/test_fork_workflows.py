"""The promises a release rests on, read from the fork's own workflows."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from ruamel.yaml import YAML

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"
OWN = ("fork-ci", "fork-linear-lanes", "fork-agent-image", "release-handoff", "fork-nous-sync")


def load(name):
    return YAML(typ="safe", pure=True).load((WORKFLOWS / f"{name}.yml").read_text(encoding="utf-8"))


def step(job, name):
    return next(s for s in job["steps"] if s.get("name", "").startswith(name))


def bash(script, cwd=None, **env):
    return subprocess.run(["bash", "-e", "-c", script], cwd=cwd, check=False, capture_output=True, text=True,
                          encoding="utf-8", env={"PATH": os.environ["PATH"], **env})


def test_the_required_check_names_exist_and_always_report():
    for name, job, check in (("fork-ci", "all-checks-pass", "All required checks pass"),
                             ("fork-linear-lanes", "pass", "Linear plugin lanes pass")):
        gate = load(name)["jobs"][job]
        assert (gate["name"], gate["if"]) == (check, "always()")
        assert set(gate["needs"]) == set(load(name)["jobs"]) - {job}


@pytest.mark.skipif(not shutil.which("jq"), reason="jq runs this gate on the hosted runners")
@pytest.mark.parametrize("change, passes", [
    ({}, True),
    ({"tests": "failure"}, False),
    ({"tests": "cancelled"}, False),
    ({"guards": "skipped"}, False),
    ({"detect": "failure"}, False),
    ({"js": "skipped"}, False),  # selected, yet did not run
    ({"js": "skipped", "frontend": "false"}, True),
    ({"tests": "skipped", "js": "skipped", "python": "false", "frontend": "false", "lint": "skipped"}, True),
    ({"lint": "skipped", "python": "false", "tests": "skipped"}, False),
    ({"tests": "skipped", "python": ""}, False),
])
def test_the_gate_passes_only_when_every_selected_lane_passed(change, passes):
    needs = {job: {"result": change.get(job, "success"), "outputs": {}} for job in ("detect", "tests", "js", "lint", "guards")}
    needs["detect"]["outputs"] = {lane: change.get(lane, "true") for lane in ("python", "frontend")}
    script = load("fork-ci")["jobs"]["all-checks-pass"]["steps"][0]["run"]
    assert (bash(script, NEEDS=json.dumps(needs)).returncode == 0) is passes


def test_the_image_is_scanned_and_gated_before_registry_access_then_attested():
    job = load("fork-agent-image")["jobs"]["publish"]
    order = [next(i for i, s in enumerate(job["steps"]) if part in s.get("uses", "") + s.get("run", "")) for part in (
        "build-push-action", "agent-image-evidence", "verify-exact-main-ci.py", "docker/login-action",
        "push-image-with-retry.py", "attest-build-provenance", "attest-sbom")]
    assert order == sorted(order)
    assert '--required-job "All required checks pass"' in job["steps"][order[2]]["run"]
    assert "refs/heads/main" in job["if"]
    assert not any(s.get("continue-on-error") for s in job["steps"])


def test_every_main_push_builds_an_image():
    # A per-push filter strands an earlier change whose own publication failed or was superseded.
    assert load("fork-agent-image")["on"]["push"] == {"branches": ["main"]}


def test_own_workflows_use_hosted_runners_and_pinned_actions():
    for name in OWN:
        text = (WORKFLOWS / f"{name}.yml").read_text(encoding="utf-8")
        assert set(re.findall(r"runs-on: (\S+)", text)) <= {"ubuntu-latest", "ubuntu-24.04"}
        for used in re.findall(r"uses: (?:&\S+ )?([^\s*]\S*)", text):
            assert used.startswith("./") or re.search(r"@[0-9a-f]{40}$", used), used


def test_pull_request_code_never_meets_a_secret():
    for name in ("fork-ci", "fork-linear-lanes"):
        text = (WORKFLOWS / f"{name}.yml").read_text(encoding="utf-8")
        assert not re.search(r"\$\{\{\s*secrets\.|secrets: inherit$|pull_request_target:|: write$", text, re.MULTILINE)


@pytest.mark.parametrize("path, runs", [
    ("tools/x.py", True), ("run_agent.py", True), ("uv.lock", True), ("brand_new_dir/x", True),
    ("tests/gateway/test_x.py", True), ("scripts/releases/x.py", True), (".github/workflows/fork-linear-lanes.yml", True),
    ("docs/x.md", False), ("apps/desktop/a.ts", False), ("scripts/ci/x.py", False), (".github/workflows/fork-ci.yml", False),
])
def test_only_changes_that_cannot_reach_the_linear_lanes_skip_them(tmp_path, path, runs):
    def git(*args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=tmp_path, check=True)

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "base")
    (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
    (tmp_path / path).write_text("x", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "change")
    script = step(load("fork-linear-lanes")["jobs"]["scope"], "Decide scope")["run"]
    out = tmp_path / "out"
    result = bash(script, cwd=tmp_path, GITHUB_EVENT_NAME="pull_request", GITHUB_OUTPUT=str(out))
    assert result.returncode == 0, result.stderr
    assert out.read_text(encoding="utf-8") == f"run={str(runs).lower()}\n"
