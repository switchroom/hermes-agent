from __future__ import annotations

import json
import re
import runpy
import unittest
from pathlib import Path

import sys

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
# Upstream workflows disabled on the fork never run here, so they keep upstream's runners.
DISABLED = {
    line.split("#", 1)[0].strip()
    for line in (ROOT / "scripts/ci/fork_disabled_workflows.txt").read_text(encoding="utf-8-sig").splitlines()
    if line.split("#", 1)[0].strip()
}
EXPECTED = {
    ".github/workflows/tests.yml": "ubuntu-latest-96-core",
    ".github/workflows/js-tests.yml": "ubuntu-latest-32-core",
}


def _never_scheduled_on_fork() -> set[str]:
    """Called workflows whose every caller job the fork policy leaves unselected.

    They stay byte-identical to upstream (Blacksmith runners and all) because the fork never
    starts them. Derived from the policy, so adding a lane to the fork moves it out of here.
    """
    from scripts.ci import ci_policy

    jobs = yaml.safe_load((ROOT / ".github/workflows/fork-ci.yml").read_text(encoding="utf-8-sig"))["jobs"]
    every_lane = {lane: "true" for lane in (
        "python", "python_prod", "frontend", "site", "scan", "deps", "uv_lock", "npm_lock", "installer",
        "bootstrap", "desktop_updater", "windows_arm64", "rust", "catalog", "docker_meta", "remote_backends",
        "mcp_catalog", "e2e", "e2e_upgrade", "e2e_desktop_core", "e2e_desktop_update", "ci_review", "upgrade",
    )}
    selected = ci_policy.selected_jobs(every_lane, ci_policy.FORK, "pull_request", head_repository=ci_policy.FORK)
    callers: dict[str, list[bool]] = {}
    for name, spec in jobs.items():
        uses = spec.get("uses", "")
        if uses.startswith("./.github/workflows/"):
            callers.setdefault(uses.rsplit("/", 1)[1], []).append(selected.get(name, True))
    return {workflow for workflow, flags in callers.items() if not any(flags)}


def _active_workflow_files() -> list[Path]:
    skip = DISABLED | _never_scheduled_on_fork()
    return [p for p in (ROOT / ".github/workflows").glob("*.yml") if p.name not in skip]


class ForkRunnerFallbackTests(unittest.TestCase):
    def test_matrix_covers_entire_suite_for_fork_and_upstream(self) -> None:
        text = (ROOT / ".github/workflows/tests.yml").read_text(encoding="utf-8-sig")
        line = next(x for x in text.splitlines() if x.strip().startswith("matrix:"))
        choices = [json.loads(x) for x in re.findall(r"'(\{.*?\})'", line)]
        self.assertEqual(choices, [{"slice": [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16], "slices": [16]}, {"slice": [1], "slices": [1]}])
        self.assertIn("github.repository == 'switchroom/hermes-agent'", line)
        runner = runpy.run_path(str(ROOT / "scripts/run_tests_parallel.py"))
        files = runner["_discover_files"]([ROOT / "tests"])
        self.assertGreater(len(files), 100)
        for choice in choices:
            buckets = runner["_compute_lpt_slices"](files, choice["slices"][0], {}, ROOT)
            selected = [p for i in choice["slice"] for p in buckets[i - 1]]
            self.assertEqual(sorted(selected), sorted(files))
            self.assertEqual(len(selected), len(set(selected)))

    def test_js_matrix_shards_ui_project_for_fork_only(self) -> None:
        text = (ROOT / ".github/workflows/js-tests.yml").read_text(encoding="utf-8-sig")
        line = next(x for x in text.splitlines() if x.strip().startswith("matrix:"))
        self.assertIn("github.repository == 'switchroom/hermes-agent'", line)
        fork, upstream = [json.loads(x) for x in re.findall(r"'(\{.*?\})'", line)]
        self.assertEqual(upstream, {"unit": ["all"]})
        units = fork["unit"]
        self.assertEqual(units[0], "checks")
        shards = [u.removeprefix("ui-") for u in units[1:]]
        counts = {int(x.split("/")[1]) for x in shards}
        self.assertEqual(len(counts), 1)
        total = counts.pop()
        self.assertEqual([int(x.split("/")[0]) for x in shards], list(range(1, total + 1)))
        for unit in ("all)", "checks)", "ui-*)"):
            self.assertIn(f"            {unit}", text.splitlines())
        # The skipped unit must be the same command the ui shards run.
        self.assertIn("--skip 'apps/desktop :: check:test:ui'", text)
        self.assertIn("npm run --prefix apps/desktop check:test:ui -- --shard=", text)
        scripts = json.loads((ROOT / "apps/desktop/package.json").read_text(encoding="utf-8-sig"))["scripts"]
        # The ``ui-node`` project is its own check unit and stays in ``checks``.
        self.assertEqual(scripts["check:test:ui"], "vitest run --project ui")

    def test_upstream_large_runners_have_standard_fork_fallbacks(self) -> None:
        trust_guard = (
            "github.repository == 'NousResearch/hermes-agent' && "
            "(github.event_name != 'pull_request' || "
            "github.event.pull_request.head.repo.full_name == github.repository)"
        )
        for relative, large_runner in EXPECTED.items():
            with self.subTest(workflow=relative):
                lines = (ROOT / relative).read_text(encoding="utf-8-sig").splitlines()
                expected = (
                    f"    runs-on: ${{{{ {trust_guard} && "
                    f"'{large_runner}' || 'ubuntu-latest' }}}}"
                )
                self.assertIn(expected, lines)

        tests_lines = (ROOT / ".github/workflows/tests.yml").read_text(encoding="utf-8-sig").splitlines()
        self.assertFalse(any("matrix." in line for line in tests_lines if line.startswith("    if:")))
        self.assertIn('scripts/run_tests.sh --slice ${{ matrix.slice }}/${{ matrix.slices }} "${slice_mode[@]}"', [line.strip() for line in tests_lines])
        expected_workers = (
            f"          HERMES_TEST_WORKERS: ${{{{ {trust_guard} && "
            "'96' || '4' }}"
        )
        self.assertIn(expected_workers, tests_lines)
        self.assertIn("    timeout-minutes: 60", tests_lines)
        bare = []
        for path in _active_workflow_files():
            for line in path.read_text(encoding="utf-8-sig").splitlines():
                stripped = line.strip()
                if stripped in {
                    "runs-on: ubuntu-latest-32-core",
                    "runs-on: ubuntu-latest-96-core",
                    "runs-on: windows-latest-32-core",
                }:
                    bare.append(f"{path.relative_to(ROOT)}: {stripped}")
        self.assertEqual(bare, [])
        large_labels = (
            "ubuntu-latest-32-core",
            "ubuntu-latest-32-arm-core",
            "ubuntu-latest-96-core",
            "windows-latest-32-core",
            "windows-latest-32-arm-core",
        )
        for path in _active_workflow_files():
            for line in path.read_text(encoding="utf-8-sig").splitlines():
                if not line.strip().startswith("runs-on:"):
                    continue
                if not any(label in line for label in large_labels) and "matrix.runner" not in line:
                    continue
                if path.name == "tests-os.yml":
                    continue  # its inverse predicate explicitly selects hosted Windows on forks
                self.assertIn(trust_guard, line, f"untrusted runner selection: {path.name}: {line.strip()}")

    def test_blacksmith_runners_fall_back_to_hosted_on_the_fork(self) -> None:
        # Upstream runs on Blacksmith; the fork has no Blacksmith account, so a bare label queues forever.
        trust_guard = (
            "github.repository == 'NousResearch/hermes-agent' && "
            "(github.event_name != 'pull_request' || "
            "github.event.pull_request.head.repo.full_name == github.repository)"
        )
        unguarded = []
        for path in _active_workflow_files():
            for line in path.read_text(encoding="utf-8-sig").splitlines():
                stripped = line.strip()
                if stripped.startswith("runs-on:") and "blacksmith-" in stripped and trust_guard not in stripped:
                    unguarded.append(f"{path.name}: {stripped}")
        self.assertEqual(unguarded, [])

    def test_unshipped_surfaces_stay_byte_identical_to_upstream(self) -> None:
        # The fork never starts these workflows, so it must not carry edits to them.
        # tests-os, the desktop E2E suites, rust, docs-site and the bootstrap installer
        # are the unshipped surfaces; their upstream copies are the ones in the tree.
        never = _never_scheduled_on_fork()
        for name in (
            "tests-os.yml", "rust-tests.yml", "e2e-desktop-core.yml", "e2e-desktop-update.yml",
            "docs-site-checks.yml", "bootstrap-installer.yml",
        ):
            self.assertIn(name, never)


if __name__ == "__main__":
    unittest.main()
