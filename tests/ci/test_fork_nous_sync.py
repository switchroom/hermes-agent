"""Fork-only: scripts/ci/fork_nous_sync.py and .github/workflows/fork-nous-sync.yml."""

from __future__ import annotations

import json
import runpy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SYNC = runpy.run_path(str(ROOT / "scripts/ci/fork_nous_sync.py"))
WORKFLOW = ROOT / ".github/workflows/fork-nous-sync.yml"


def g(cwd, *args):
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
        cwd=cwd, check=True, capture_output=True, text=True,
    ).stdout.strip()


class TryMergeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name) / "repo"
        self.repo.mkdir()
        g(self.repo, "init", "-q", "-b", "main")
        (self.repo / "a.txt").write_text("one\n")
        (self.repo / ".github/workflows").mkdir(parents=True)
        (self.repo / ".github/workflows/ci.yaml").write_text("name: CI\n")
        g(self.repo, "add", "-A")
        g(self.repo, "commit", "-qm", "base")
        g(self.repo, "branch", "up")
        self.out = Path(self.tmp.name) / "out.json"

    def tearDown(self):
        self.tmp.cleanup()

    def run_merge(self):
        cutoff = g(self.repo, "rev-parse", "up")
        SYNC["try_merge"](str(self.repo), cutoff, str(self.out), "sync")
        return json.loads(self.out.read_text())

    def test_noop_when_upstream_is_ancestor(self):
        self.assertEqual(self.run_merge()["status"], "noop")

    def test_clean_merge_is_committed_with_cutoff_and_count(self):
        g(self.repo, "checkout", "-q", "up")
        (self.repo / "b.txt").write_text("up\n")
        g(self.repo, "add", "-A")
        g(self.repo, "commit", "-qm", "up1")
        g(self.repo, "checkout", "-q", "main")
        (self.repo / "c.txt").write_text("fork\n")
        g(self.repo, "add", "-A")
        g(self.repo, "commit", "-qm", "fork1")
        res = self.run_merge()
        self.assertEqual(res["status"], "ready")
        self.assertEqual(res["commits"], 1)
        self.assertEqual(res["cutoff"], g(self.repo, "rev-parse", "up"))
        self.assertEqual(res["head"], g(self.repo, "rev-parse", "HEAD"))
        parents = g(self.repo, "rev-list", "--parents", "-n1", "HEAD").split()
        self.assertEqual(len(parents), 3, "merge commit, Nous stays an ancestor")

    def test_conflict_aborts_and_lists_files(self):
        g(self.repo, "checkout", "-q", "up")
        (self.repo / "a.txt").write_text("upstream\n")
        g(self.repo, "commit", "-qam", "up edit")
        g(self.repo, "checkout", "-q", "main")
        (self.repo / "a.txt").write_text("fork\n")
        g(self.repo, "commit", "-qam", "fork edit")
        before = g(self.repo, "rev-parse", "HEAD")
        res = self.run_merge()
        self.assertEqual(res["status"], "conflicts")
        self.assertEqual(res["conflict_files"], ["a.txt"])
        self.assertEqual(res["surface_regenerates"], [])
        self.assertEqual(g(self.repo, "rev-parse", "HEAD"), before)
        self.assertEqual(g(self.repo, "status", "--porcelain"), "")

    SURFACE = "tests/fixtures/prompt_surface/surfaces.json"
    # Stands in for scripts/ci/prompt_surface.py: renders the snapshot from the merged tree's tools.
    RENDER = ("import pathlib\n"
              "tools = sorted(p.name for p in pathlib.Path('tools').iterdir())\n"
              "pathlib.Path('tests/fixtures/prompt_surface/surfaces.json').write_text(' '.join(tools) + '\\n')\n")

    def surface_conflict(self):
        """Nous and the fork each add a tool, and each rewrites the rendered snapshot's one line."""
        (self.repo / "scripts/ci").mkdir(parents=True)
        (self.repo / "scripts/ci/prompt_surface.py").write_text(self.RENDER)
        (self.repo / "tests/fixtures/prompt_surface").mkdir(parents=True, exist_ok=True)
        (self.repo / "tools").mkdir()
        (self.repo / "tools/base").write_text("base\n")
        (self.repo / self.SURFACE).write_text("base\n")
        g(self.repo, "add", "-A")
        g(self.repo, "commit", "-qm", "snapshot")
        g(self.repo, "branch", "-f", "up")
        for branch, tool in (("up", "nous"), ("main", "fork")):
            g(self.repo, "checkout", "-q", branch)
            (self.repo / "tools" / tool).write_text(tool + "\n")
            (self.repo / self.SURFACE).write_text(f"base {tool}\n")
            g(self.repo, "add", "-A")
            g(self.repo, "commit", "-qm", tool)

    def test_snapshot_conflict_takes_nous_then_regenerates_on_the_merged_tree(self):
        self.surface_conflict()
        res = self.run_merge()
        self.assertEqual(res["status"], "ready")
        self.assertEqual(res["surface_taken_from_nous"], [self.SURFACE])
        merge = res["head"]
        res = SYNC["regenerate_surface"](str(self.repo), str(self.out), sys.executable)
        self.assertEqual(res["status"], "ready")
        self.assertTrue(res["surface_regenerated"])
        self.assertNotEqual(res["head"], merge, "the render is amended into the merge commit")
        self.assertEqual(res["head"], g(self.repo, "rev-parse", "HEAD"))
        self.assertEqual((self.repo / self.SURFACE).read_text(), "base fork nous\n")
        parents = g(self.repo, "rev-list", "--parents", "-n1", "HEAD").split()
        self.assertEqual(parents[1:], [g(self.repo, "rev-parse", "HEAD^1"), g(self.repo, "rev-parse", "up")])
        self.assertNotIn("Conflicts", g(self.repo, "log", "-1", "--format=%B"))
        self.assertEqual(g(self.repo, "status", "--porcelain", "--untracked-files=no"), "")
        self.assertIn("re-rendered on the merged tree", SYNC["pr_body"](res, "https://run"))

    def test_snapshot_conflict_without_a_render_is_still_a_conflict(self):
        self.surface_conflict()
        self.run_merge()
        res = SYNC["regenerate_surface"](str(self.repo), str(self.out), "")
        self.assertEqual(res["status"], "conflicts")
        self.assertEqual(res["conflict_files"], [self.SURFACE])
        self.assertEqual(json.loads(self.out.read_text())["status"], "conflicts")

    def test_a_conflict_outside_the_snapshot_still_stops_the_sync(self):
        self.surface_conflict()
        g(self.repo, "checkout", "-q", "up")
        (self.repo / "a.txt").write_text("upstream\n")
        g(self.repo, "commit", "-qam", "up edit")
        g(self.repo, "checkout", "-q", "main")
        (self.repo / "a.txt").write_text("fork\n")
        g(self.repo, "commit", "-qam", "fork edit")
        before = g(self.repo, "rev-parse", "HEAD")
        res = self.run_merge()
        self.assertEqual(res["status"], "conflicts")
        self.assertEqual(res["conflict_files"], ["a.txt"], "the generated snapshot is not a conflict to resolve")
        self.assertEqual(res["surface_regenerates"], [self.SURFACE])
        self.assertEqual(g(self.repo, "rev-parse", "HEAD"), before)

    def test_a_failing_render_keeps_the_conflict_and_drops_the_merge_head(self):
        self.surface_conflict()
        g(self.repo, "checkout", "-q", "main")
        (self.repo / "scripts/ci/prompt_surface.py").write_text("raise SystemExit(1)\n")
        g(self.repo, "commit", "-qam", "broken render")
        self.run_merge()
        res = SYNC["regenerate_surface"](str(self.repo), str(self.out), sys.executable)
        self.assertEqual(res["status"], "conflicts")
        self.assertNotIn("head", res, "conflicts compare against the pre-merge fork")
        self.assertFalse(res["surface_regenerated"])

    def test_a_snapshot_file_nous_deleted_is_dropped_from_the_merge(self):
        extra = "tests/fixtures/prompt_surface/old.json"
        g(self.repo, "checkout", "-q", "main")
        (self.repo / "tests/fixtures/prompt_surface").mkdir(parents=True)
        (self.repo / extra).write_text("shared\n")
        g(self.repo, "add", "-A")
        g(self.repo, "commit", "-qm", "shared snapshot file")
        self.surface_conflict()  # starts both sides from main's tip
        g(self.repo, "checkout", "-q", "up")
        g(self.repo, "rm", "-q", extra)
        g(self.repo, "commit", "-qm", "nous deletes")
        g(self.repo, "checkout", "-q", "main")
        (self.repo / extra).write_text("fork edit\n")
        g(self.repo, "commit", "-qam", "fork edits")
        res = self.run_merge()
        self.assertEqual(res["status"], "ready")
        self.assertEqual(sorted(res["surface_taken_from_nous"]), [extra, self.SURFACE])
        self.assertFalse((self.repo / extra).exists())
        self.assertEqual(len(g(self.repo, "rev-list", "--parents", "-n1", "HEAD").split()), 3)

    def test_a_clean_merge_is_still_rerendered(self):
        self.surface_conflict()
        g(self.repo, "checkout", "-q", "main")
        g(self.repo, "checkout", "-q", "up", "--", self.SURFACE)  # the fork matches Nous: no conflict
        g(self.repo, "commit", "-qam", "match nous")
        res = self.run_merge()
        self.assertEqual(res["status"], "ready")
        self.assertNotIn("surface_taken_from_nous", res)
        res = SYNC["regenerate_surface"](str(self.repo), str(self.out), sys.executable)
        self.assertEqual((self.repo / self.SURFACE).read_text(), "base fork nous\n")
        self.assertEqual(res["status"], "ready")
        res = SYNC["regenerate_surface"](str(self.repo), str(self.out), "")
        self.assertEqual(res["status"], "ready", "a clean merge is left to the PR's own CI")

    def test_new_enabled_upstream_workflow_stops_the_sync(self):
        g(self.repo, "checkout", "-q", "up")
        (self.repo / ".github/workflows/brand-new.yml").write_text("name: x\n")
        g(self.repo, "add", "-A")
        g(self.repo, "commit", "-qm", "new workflow")
        g(self.repo, "checkout", "-q", "main")
        (self.repo / "c.txt").write_text("fork\n")
        g(self.repo, "add", "-A")
        g(self.repo, "commit", "-qm", "fork1")
        res = self.run_merge()
        self.assertEqual(res["status"], "new_workflow")
        self.assertEqual(res["new_workflows"], ["brand-new.yml"])

    def test_upstream_change_to_a_copied_ci_file_is_reported_not_blocked(self):
        # The fork runs its own copy of some Nous CI files and never edits the Nous file, so the
        # merge is clean; the sync names the copies to port instead of failing.
        upstream, (copy,) = next(iter(SYNC["fork_copies"]().items()))
        g(self.repo, "checkout", "-q", "up")
        (self.repo / upstream).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / upstream).write_text("name: changed upstream\n")
        g(self.repo, "add", "-A")
        g(self.repo, "commit", "-qm", "upstream CI change")
        g(self.repo, "checkout", "-q", "main")
        (self.repo / "c.txt").write_text("fork\n")
        g(self.repo, "add", "-A")
        g(self.repo, "commit", "-qm", "fork1")
        res = self.run_merge()
        self.assertEqual(res["status"], "ready")
        self.assertEqual(res["fork_copies_to_review"], [copy])
        body = SYNC["pr_body"](res, "https://run")
        self.assertIn(f"`{copy}`", body)
        self.assertIn("not a blocker", body)

    def test_upstream_change_to_a_wrapped_script_names_every_wrapper(self):
        # Scripts are wrapped, not copied: one Nous file can have more than one fork entry point.
        upstream, wrappers = "scripts/run_tests_parallel.py", SYNC["fork_copies"]()["scripts/run_tests_parallel.py"]
        self.assertGreater(len(wrappers), 1)
        g(self.repo, "checkout", "-q", "up")
        (self.repo / upstream).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / upstream).write_text("# changed upstream\n")
        g(self.repo, "add", "-A")
        g(self.repo, "commit", "-qm", "upstream runner change")
        g(self.repo, "checkout", "-q", "main")
        res = self.run_merge()
        self.assertEqual(res["status"], "ready")
        self.assertEqual(res["fork_copies_to_review"], sorted(wrappers))

    def test_a_sync_that_leaves_the_copied_files_alone_reports_nothing(self):
        g(self.repo, "checkout", "-q", "up")
        (self.repo / "b.txt").write_text("up\n")
        g(self.repo, "add", "-A")
        g(self.repo, "commit", "-qm", "up1")
        g(self.repo, "checkout", "-q", "main")
        (self.repo / "c.txt").write_text("fork\n")
        g(self.repo, "add", "-A")
        g(self.repo, "commit", "-qm", "fork1")
        res = self.run_merge()
        self.assertEqual(res["fork_copies_to_review"], [])
        self.assertEqual(res["needs_ci_reviewed"], [])
        body = SYNC["pr_body"](res, "https://run")
        self.assertNotIn("Follow-up", body)
        self.assertNotIn("ci-reviewed", body)

    def upstream_commit(self, paths):
        g(self.repo, "checkout", "-q", "up")
        for path in paths:
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / path).write_text("x\n")
        g(self.repo, "add", "-A")
        g(self.repo, "commit", "-qm", "upstream")
        g(self.repo, "checkout", "-q", "main")

    def test_label_gated_upstream_files_are_named_but_ci_scripts_are_not(self):
        # .pth and the MCP catalog keep ci-reviewed for every PR, the sync's own included; a
        # scripts/ci change alone does not (ci_policy). The sync reports, never labels itself.
        self.upstream_commit(["optional-mcps/new.yaml", "pkg/evil.pth", "scripts/ci/helper.py"])
        res = self.run_merge()
        self.assertEqual(res["status"], "ready")
        self.assertEqual(res["needs_ci_reviewed"],
                         ["`pkg/evil.pth` (.pth file)", "`optional-mcps/new.yaml` (MCP catalog)"])
        body = SYNC["pr_body"](res, "https://run")
        self.assertIn("Needs the `ci-reviewed` label", body)
        self.assertIn("`pkg/evil.pth`", body)
        self.assertNotIn("scripts/ci/helper.py", body)

    def test_a_sync_at_the_file_cap_needs_the_label_and_says_why(self):
        # CI treats 300 or more changed files as an unknown list and fails closed: label required.
        self.upstream_commit([f"agent/mod_{i}.py" for i in range(300)])
        res = self.run_merge()
        self.assertEqual(res["status"], "ready")
        self.assertEqual(len(res["needs_ci_reviewed"]), 1)
        self.assertIn("300 changed files", res["needs_ci_reviewed"][0])
        self.assertIn("300-file cap", res["needs_ci_reviewed"][0])
        self.assertIn("Needs the `ci-reviewed` label", SYNC["pr_body"](res, "https://run"))

    def test_a_sync_under_the_cap_with_only_code_needs_no_label(self):
        self.upstream_commit([f"agent/mod_{i}.py" for i in range(120)])
        self.assertEqual(self.run_merge()["needs_ci_reviewed"], [])

    def test_github_config_outside_workflows_and_actions_needs_the_label(self):
        self.upstream_commit([".github/ISSUE_TEMPLATE/bug.yml"])
        res = self.run_merge()
        self.assertEqual(res["needs_ci_reviewed"],
                         ["`.github/ISSUE_TEMPLATE/bug.yml` (CI config outside .github/workflows "
                          "and .github/actions)"])

    def test_policy_failure_is_reported_as_a_possible_label_need(self):
        # A broken report helper must not stop the sync, and must not claim "no label needed".
        reasons = SYNC["label_required_files"](str(self.repo), "0" * 40, "f" * 40)
        self.assertEqual(len(reasons), 1)
        self.assertTrue(reasons[0].startswith("unknown:"))

    def test_workflow_helper_ignores_disabled_and_existing(self):
        found = SYNC["new_enabled_workflows"]({"ci.yaml"}, {"ci.yaml", "nix.yml", "x.yml"}, {"nix.yml"})
        self.assertEqual(found, ["x.yml"])


class RulesetTests(unittest.TestCase):
    RS = {
        "id": 1, "name": "n", "target": "branch", "enforcement": "active",
        "conditions": {"ref_name": {"include": ["~DEFAULT_BRANCH"], "exclude": []}},
        "bypass_actors": [],
        "rules": [
            {"type": "deletion"},
            {"type": "merge_queue", "parameters": {"merge_method": "SQUASH", "max_entries_to_merge": 1}},
        ],
    }

    def test_flip_changes_only_the_merge_method_and_original_is_untouched(self):
        body = SYNC["ruleset_with_method"](self.RS, "MERGE")
        self.assertEqual(SYNC["queue_method"](body), "MERGE")
        self.assertEqual(SYNC["queue_method"](self.RS), "SQUASH")
        back = SYNC["ruleset_with_method"](body, "SQUASH")
        self.assertEqual(back["rules"], self.RS["rules"])
        self.assertNotIn("id", body)


class ArmGuardTests(unittest.TestCase):
    RS = RulesetTests.RS
    FAKED = ("gh_json", "gh", "put_ruleset", "find_queue_ruleset", "queued_prs")

    def run_arm(self, queue, put_fails_on=None, others=None, rs=None, state="MERGED",
                wait=True, final_state=None):
        """arm -> wait-merge -> finalize, as the workflow runs them, against a fake GitHub."""
        rs = rs or self.RS
        g_ = SYNC["arm"].__globals__
        saved = {k: g_[k] for k in self.FAKED}
        puts, calls = [], []
        pr = {"state": state}

        def put(repo, rid, body):
            puts.append(SYNC["queue_method"](body))
            if put_fails_on and len(puts) == put_fails_on:
                raise RuntimeError("boom")

        def fake_json(args, check=True):
            if args[:2] == ["pr", "list"]:
                return others or []
            return dict(pr)

        g_.update(gh_json=fake_json, gh=lambda args, check=True: calls.append(args),
                  put_ruleset=put, find_queue_ruleset=lambda repo: rs, queued_prs=lambda repo: queue)
        tmp = Path(tempfile.mkdtemp())
        armed, waited, out = tmp / "armed.json", tmp / "waited.json", tmp / "arm.json"
        try:
            SYNC["arm"]("r/r", 7, "abc", str(armed), 0, sleep=lambda s: None)
            if wait and json.loads(armed.read_text())["status"] == "armed":
                ticks = iter(range(0, 10_000, 10))
                SYNC["wait_merge"]("r/r", 7, str(waited), 60, sleep=lambda s: None,
                                   now=lambda: next(ticks))
            pr["state"] = final_state or pr["state"]
            SYNC["finalize"]("r/r", 7, "abc", str(armed), str(waited), str(out))
        finally:
            g_.update(saved)
        self.calls = calls
        return json.loads(out.read_text()), puts

    def test_directly_queued_pr_without_auto_merge_blocks_the_flip(self):
        res, puts = self.run_arm(queue=[368])
        self.assertEqual(res["status"], "queue_busy")
        self.assertEqual(puts, [])

    def test_own_queue_entry_is_not_busy(self):
        res, puts = self.run_arm(queue=[7])
        self.assertEqual(res["status"], "merged")
        self.assertEqual(puts, ["MERGE", "SQUASH"])
        self.assertIn(["pr", "merge", "7", "-R", "r/r", "--auto", "--merge", "--match-head-commit", "abc"],
                      self.calls)

    def test_merge_queue_takes_the_sync_while_other_prs_are_queued(self):
        # The fork queue merges with MERGE: a busy queue is no reason to give up on the sync.
        merge_rs = SYNC["ruleset_with_method"](self.RS, "MERGE")
        merge_rs["id"] = 1
        others = [{"number": 450, "autoMergeRequest": {"enabledAt": "t"}}]
        res, puts = self.run_arm(queue=[368], others=others, rs=merge_rs)
        self.assertEqual(res["status"], "merged")
        self.assertEqual(puts, [], "no ruleset write when the queue already merges with MERGE")
        self.assertFalse(res["ruleset_restored"])

    def test_restore_failure_is_reported_and_result_written(self):
        res, _puts = self.run_arm(queue=[], put_fails_on=2)
        self.assertEqual(res["status"], "ruleset_restore_failed")

    def test_timeout_disables_auto_merge_and_restores_the_queue(self):
        res, puts = self.run_arm(queue=[], state="OPEN")
        self.assertEqual(res["status"], "merge_timeout")
        self.assertEqual(puts, ["MERGE", "SQUASH"])
        self.assertIn(["pr", "merge", "7", "-R", "r/r", "--disable-auto"], self.calls)

    def test_a_killed_wait_still_restores_the_queue(self):
        # The wait step timed out or the run was cancelled: no waited.json, finalize still runs.
        res, puts = self.run_arm(queue=[], state="OPEN", wait=False)
        self.assertEqual(res["status"], "error")
        self.assertEqual(puts, ["MERGE", "SQUASH"])
        self.assertIn("wrote no result", res["detail"])

    def test_a_merge_landing_after_the_wait_counts_as_merged(self):
        res, _puts = self.run_arm(queue=[], state="OPEN", final_state="MERGED")
        self.assertEqual(res["status"], "merged")
        self.assertNotIn(["pr", "merge", "7", "-R", "r/r", "--disable-auto"], self.calls)


class CheckStateTests(unittest.TestCase):
    def test_wait_ci_reports_green_red_and_timeout(self):
        fn = SYNC["wait_ci"]
        states = iter([None, None, "success"])
        SYNC["check_state"].__globals__["check_state"] = lambda repo, sha: next(states)
        self.assertEqual(fn("r", "s", 100, interval_s=1, sleep=lambda s: None), "success")
        SYNC["check_state"].__globals__["check_state"] = lambda repo, sha: "red"
        self.assertEqual(fn("r", "s", 100, interval_s=1, sleep=lambda s: None), "red")
        ticks = iter(range(0, 1000, 60))
        SYNC["check_state"].__globals__["check_state"] = lambda repo, sha: None
        self.assertEqual(
            fn("r", "s", 120, interval_s=1, sleep=lambda s: None, now=lambda: next(ticks)), "timeout")

    def test_a_failing_api_call_is_retried_not_fatal(self):
        import subprocess as sp

        fn = SYNC["wait_ci"]
        calls = iter([sp.CalledProcessError(1, "gh", stderr="HTTP 502"), "success"])

        def flaky(repo, sha):
            item = next(calls)
            if isinstance(item, Exception):
                raise item
            return item

        SYNC["check_state"].__globals__["check_state"] = flaky
        self.assertEqual(fn("r", "s", 100, interval_s=1, sleep=lambda s: None), "success")

    def test_an_api_failing_until_the_deadline_is_an_error_not_a_ci_timeout(self):
        import subprocess as sp

        def broken(repo, sha):
            raise sp.CalledProcessError(1, "gh", stderr="Bad credentials")

        SYNC["check_state"].__globals__["check_state"] = broken
        ticks = iter(range(0, 1000, 60))
        self.assertEqual(SYNC["wait_ci"]("r", "s", 120, interval_s=1, sleep=lambda s: None,
                                         now=lambda: next(ticks)), "error")


class WorkflowTests(unittest.TestCase):
    text = WORKFLOW.read_text(encoding="utf-8")

    def test_fork_only_and_not_in_the_disabled_list(self):
        disabled = SYNC["disabled_names"]()
        self.assertNotIn("fork-nous-sync.yml", disabled)
        self.assertEqual(self.text.count("github.repository == 'switchroom/hermes-agent'"), 2)

    def test_real_runs_require_the_private_plugin_check(self):
        self.assertIn("REQUIRE_PRIVATE: ${{ inputs.dry_run != true && '--require-private' || '' }}", self.text)
        self.assertIn("$PRIVATE_ARGS $REQUIRE_PRIVATE --out", self.text)

    def test_scheduled_and_dispatchable_with_dry_run(self):
        self.assertIn("schedule:", self.text)
        self.assertIn("workflow_dispatch:", self.text)
        self.assertIn("dry_run:", self.text)

    def test_merge_job_holds_no_credentials(self):
        merge = self.text.split("  plugins:")[0]
        self.assertNotIn("secrets.", merge)

    def publish_steps(self):
        import yaml

        job = yaml.safe_load(self.text)["jobs"]["publish"]
        return job, job["steps"], {s.get("id"): s for s in job["steps"]}

    def test_publish_deadlines_fit_inside_their_step_and_job_timeouts(self):
        # A step or job killed mid-arm skips the script's result write, so every script deadline
        # ends before its step, and every step together fits inside the job.
        import re

        job, ordered, steps = self.publish_steps()

        def minutes(step, flag):
            return int(re.search(rf"{flag} (\d+)", steps[step]["run"]).group(1))

        self.assertLess(minutes("ci", "--timeout-min"), steps["ci"]["timeout-minutes"])
        self.assertLess(minutes("arm", "--busy-timeout-min"), steps["arm"]["timeout-minutes"])
        self.assertLess(minutes("wait", "--merge-timeout-min"), steps["wait"]["timeout-minutes"])
        self.assertTrue(all("timeout-minutes" in s for s in ordered), "a step without a timeout")
        self.assertLess(sum(s["timeout-minutes"] for s in ordered), job["timeout-minutes"])
        # The run ahead of the sync and its own (max_entries_to_build=2), up to 75 minutes each.
        self.assertGreaterEqual(minutes("wait", "--merge-timeout-min"), 2 * 75)

    def test_no_step_uses_an_app_token_more_than_an_hour_after_it_was_minted(self):
        # An App installation token expires after one hour; the long waits use the job token.
        _job, ordered, steps = self.publish_steps()
        mints = [i for i, s in enumerate(ordered) if s.get("uses") == "./.github/actions/get-app-token"]
        self.assertEqual(len(mints), 3)
        for i in mints:
            ref = "${{ steps." + ordered[i]["id"] + ".outputs.token }}"
            for j in range(i + 1, len(ordered)):
                if (ordered[j].get("env") or {}).get("GH_TOKEN") == ref:
                    age = sum(s["timeout-minutes"] for s in ordered[i:j + 1])
                    self.assertLessEqual(age, 60, f"{ordered[j].get('id')} may run on an expired token")
        for step in ("ci", "wait"):
            self.assertEqual(steps[step]["env"]["GH_TOKEN"], "${{ github.token }}")

    def test_finalize_runs_after_a_failed_or_cancelled_step(self):
        _job, _ordered, steps = self.publish_steps()
        for step in ("finalize-token", "finalize"):
            self.assertTrue(steps[step]["if"].startswith("always() && "))
        self.assertIn("finalize --repo", steps["finalize"]["run"])
        self.assertIn("--armed", steps["finalize"]["run"])

    def jobs(self):
        import yaml

        return yaml.safe_load(self.text)["jobs"]

    def test_sync_names_no_person_or_private_repo(self):
        # Public repo: the private plugin repo comes from a masked secret, and the merge commit
        # and PR body carry the bot, never a person.
        self.assertIn("PRIVATE_FLEET_REPO: ${{ secrets.PRIVATE_FLEET_REPO }}", self.text)
        self.assertIn("@github.com/${PRIVATE_FLEET_REPO}.git", self.text)
        self.assertNotIn("vars.PRIVATE_FLEET_REPO", self.text)
        source = (ROOT / "scripts/ci/fork_nous_sync.py").read_text(encoding="utf-8")
        self.assertIn('"user.name=github-actions[bot]"', source)
        self.assertIn("user.email=41898282+github-actions[bot]@users.noreply.github.com", source)
        for text in (self.text, source):
            self.assertNotRegex(text, r"user\.email[ =]\"?(?![\"]|41898282\+github-actions)")
            self.assertNotIn("Author: ", text)

    def test_helper_checkouts_never_land_on_a_tracked_path(self):
        # A sparse checkout also writes the repo's root files into its path, so a helper checked
        # out over a tracked directory (it once used tools/) dirties the tree under test and
        # every merge touching those files fails with "local changes would be overwritten".
        tracked = set(subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True,
                                     text=True, check=True).stdout.splitlines())
        tops = {p.split("/", 1)[0] for p in tracked}
        seen = 0
        for name, job in self.jobs().items():
            for step in job.get("steps", []):
                path = (step.get("with") or {}).get("path", "")
                if not str(step.get("uses", "")).startswith("actions/checkout@") or not path:
                    continue
                seen += 1
                top = str(path).strip("/").split("/", 1)[0]
                self.assertFalse(top in tops, f"{name}: helper checkout path {path!r} is tracked")
                if top != ".nous-sync-helper":
                    continue
                for run in (s.get("run", "") for s in job["steps"]):
                    self.assertNotIn("$GITHUB_WORKSPACE/tools/", run)
        self.assertGreaterEqual(seen, 1)

    def test_tags_are_copied_before_the_sync_pr_opens_and_never_hold_it_back(self):
        # The queue build of the sync commit stamps the version from the tags it can reach, so
        # they must exist before the PR is queued; a failed copy must not stop the merge.
        jobs = self.jobs()
        self.assertIn("tags", jobs["publish"]["needs"])
        self.assertTrue(jobs["publish"]["if"].startswith("${{ !cancelled() && "))
        self.assertIn("needs.merge.outputs.status == 'ready' && needs.plugins.result == 'success'",
                      jobs["publish"]["if"])
        tags = jobs["tags"]
        self.assertEqual(tags["needs"], ["merge", "plugins"])
        self.assertEqual(tags["if"], "${{ !cancelled() && needs.merge.result == 'success' }}")
        self.assertIn("tags", jobs["report"]["needs"])

    def test_tags_job_reaches_the_cutoff_only_on_a_clean_checked_merge(self):
        steps = {s.get("name"): s for s in self.jobs()["tags"]["steps"]}
        copy = steps["Copy the tags"]
        self.assertEqual(copy["env"]["BRINGS"],
                         "${{ needs.merge.outputs.status == 'ready' && needs.plugins.result == 'success' }}")
        self.assertIn('args+=(--root "$CUTOFF")', copy["run"])
        self.assertIn("args=(--root refs/remotes/origin/main)", copy["run"])
        self.assertIn("args+=(--dry-run)", copy["run"])
        self.assertEqual(steps["Mint an App token for the tag push"]["if"], "inputs.dry_run != true")

    def test_this_trees_tag_triggered_workflows_are_all_on_the_disabled_list(self):
        """A drift alarm for this tree only. It proves nothing about a tag push at run time:
        that runs the tagged Nous tree, which copy-tags checks against the live workflow state
        (CopyTagsTests)."""
        import yaml

        disabled = SYNC["disabled_names"]()
        firing = [path.name for path in sorted((ROOT / ".github/workflows").glob("*.y*ml"))
                  if SYNC["fires_on_tags"](yaml.safe_load(path.read_text(encoding="utf-8")).get(True))
                  and path.name not in disabled]
        self.assertEqual(firing, [])

    def test_tags_job_reads_workflow_state_with_the_job_token(self):
        tags = self.jobs()["tags"]
        self.assertEqual(tags["permissions"], {"contents": "read", "actions": "read"})
        copy = next(s for s in tags["steps"] if s.get("name") == "Copy the tags")
        self.assertEqual(copy["env"]["GH_TOKEN"], "${{ github.token }}")
        self.assertIn('--repo "$REPO"', copy["run"])
        record = next(s for s in tags["steps"] if s.get("name") == "Record a failure before the copy")
        self.assertEqual(record["if"], "failure()")


class CopyTagsTests(unittest.TestCase):
    """copy-tags against real repositories: a Nous clone, a bare fork and the job's clone."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.up, self.fork, self.work = root / "up", root / "fork.git", root / "work"
        self.out = root / "tags.json"
        g(root, "init", "-q", "-b", "main", str(self.up))
        self.c = []
        for i in range(3):
            (self.up / "f.txt").write_text(f"{i}\n")
            g(self.up, "add", "-A")
            g(self.up, "commit", "-qm", f"c{i}")
            self.c.append(g(self.up, "rev-parse", "HEAD"))
        g(self.up, "tag", "-a", "-m", "release", "v1.0.0", self.c[0])
        g(self.up, "tag", "v1.0.1", self.c[1])  # lightweight
        g(self.up, "tag", "-a", "-m", "release", "v1.0.2", self.c[2])
        g(self.up, "tag", "v1.0.3+canary.20261111T064456Z", self.c[0])
        g(self.up, "tag", "nightly", self.c[0])
        g(root, "init", "-q", "--bare", "-b", "main", str(self.fork))
        # Fork main has c1 merged; c2 is what the next sync brings in.
        g(self.up, "push", "-q", str(self.fork), f"{self.c[1]}:refs/heads/main", "refs/tags/v1.0.0")
        g(root, "init", "-q", str(self.work))
        g(self.work, "remote", "add", "origin", str(self.fork))
        g(self.work, "fetch", "-q", "--no-tags", "origin", "+refs/heads/main:refs/remotes/origin/main",
          "+refs/tags/*:refs/fork-tags/*")

    def copy(self, roots=("refs/remotes/origin/main",), dry_run=False, state=None):
        def no_api(repo, name):
            raise AssertionError(f"unexpected workflow lookup: {name}")

        rc = SYNC["copy_tags"](str(self.work), str(self.up), "origin", list(roots), str(self.out),
                               dry_run, repo="o/fork", state=state or no_api)
        return rc, json.loads(self.out.read_text())

    def tag_with_workflow(self, text, name="release.yml"):
        """A Nous commit carrying one workflow, tagged v1.1.0, and in the cutoff's history."""
        (self.up / ".github/workflows" / name).parent.mkdir(parents=True, exist_ok=True)
        (self.up / ".github/workflows" / name).write_text(text)
        g(self.up, "add", "-A")
        g(self.up, "commit", "-qm", "workflow")
        commit = g(self.up, "rev-parse", "HEAD")
        g(self.up, "tag", "-a", "-m", "release", "v1.1.0", commit)
        g(self.work, "fetch", "-q", "--no-tags", str(self.up), commit)
        return ("refs/remotes/origin/main", commit)

    TAG_WORKFLOW = "on:\n  push:\n    tags: ['v*']\njobs: {}\n"

    def guard(self, state_of, text=TAG_WORKFLOW, name="release.yml"):
        roots = self.tag_with_workflow(text, name)
        asked = []

        def state(repo, name):
            asked.append((repo, name))
            if isinstance(state_of, Exception):
                raise state_of
            return state_of

        rc, res = self.copy(roots=roots, state=state)
        return rc, res, asked

    def test_a_tag_whose_tree_starts_an_unregistered_workflow_is_held(self):
        rc, res, asked = self.guard("unregistered")
        self.assertEqual(asked, [("o/fork", "release.yml")])
        self.assertEqual((rc, res["status"]), (1, "held"))
        self.assertEqual(res["unsafe"], [{"tag": "v1.1.0", "reason": "would start release.yml (unregistered)"}])
        self.assertIn("v1.1.0", res["planned"])
        self.assertNotIn("v1.1.0", res["copied"])
        self.assertEqual(self.fork_tag("v1.1.0"), "")
        self.assertEqual(self.fork_tag("v1.0.1"), self.c[1], "a safe tag still goes")

    def test_a_tag_whose_tree_starts_an_active_workflow_is_held(self):
        rc, res, _asked = self.guard("active", text="on: [push]\njobs: {}\n")
        self.assertEqual((rc, res["unsafe"][0]["reason"]), (1, "would start release.yml (active)"))
        self.assertEqual(self.fork_tag("v1.1.0"), "")

    def test_a_disabled_tag_workflow_lets_the_tag_through(self):
        rc, res, asked = self.guard("disabled_manually", text="on:\n  create:\njobs: {}\n")
        self.assertEqual((rc, res["status"], res["unsafe"]), (0, "copied", []))
        self.assertEqual(asked, [("o/fork", "release.yml")])
        self.assertEqual(self.fork_tag("v1.1.0"), g(self.up, "rev-parse", "refs/tags/v1.1.0"))

    def test_an_api_error_holds_the_tag(self):
        rc, res, _asked = self.guard(RuntimeError("HTTP 502"))
        self.assertEqual((rc, res["status"]), (1, "held"))
        self.assertIn("could not check its workflows", res["unsafe"][0]["reason"])
        self.assertEqual(self.fork_tag("v1.1.0"), "")

    def test_an_unparseable_workflow_holds_the_tag(self):
        rc, res, asked = self.guard("disabled_manually", text="on: [push\n")
        self.assertEqual((rc, asked), (1, []))
        self.assertIn("could not check its workflows", res["unsafe"][0]["reason"])

    def test_workflow_state_reads_404_as_unregistered_and_raises_on_other_errors(self):
        import subprocess as sp

        g_ = SYNC["workflow_state"].__globals__
        saved = g_["gh"]
        answers = iter([sp.CompletedProcess([], 1, "", "gh: Not Found (HTTP 404)"),
                        sp.CompletedProcess([], 1, "", "gh: Server Error (HTTP 502)"),
                        sp.CompletedProcess([], 0, json.dumps({"state": "disabled_manually"}), "")])
        g_["gh"] = lambda args, check=True: next(answers)
        try:
            self.assertEqual(SYNC["workflow_state"]("o/fork", "x.yml"), "unregistered")
            with self.assertRaises(RuntimeError):
                SYNC["workflow_state"]("o/fork", "x.yml")
            self.assertEqual(SYNC["workflow_state"]("o/fork", "x.yml"), "disabled_manually")
        finally:
            g_["gh"] = saved

    def test_a_non_ascii_workflow_name_is_read_not_skipped(self):
        # ls-tree without -z C-quotes it ("caf\303\251.yml"), which no longer ends in .yml.
        rc, res, asked = self.guard("unregistered", name="café.yml")
        self.assertEqual((rc, asked), (1, [("o/fork", "café.yml")]))
        self.assertEqual(res["unsafe"][0]["reason"], "would start café.yml (unregistered)")
        self.assertEqual(self.fork_tag("v1.1.0"), "")

    def test_an_upper_case_suffix_is_still_a_workflow(self):
        rc, res, asked = self.guard("unregistered", name="r.YML")
        self.assertEqual(res["unsafe"][0]["reason"], "would start r.YML (unregistered)")
        self.assertEqual((rc, asked), (1, [("o/fork", "r.YML")]))
        self.assertEqual(self.fork_tag("v1.1.0"), "")

    def test_an_entry_that_is_not_a_workflow_file_holds_the_tag(self):
        for name in ("notes.txt", "nested/inner.yml"):
            with self.subTest(name=name):
                self.setUp()
                rc, res, asked = self.guard(RuntimeError("never asked"), name=name)
                self.assertEqual((rc, asked), (1, []))
                self.assertIn("is not a regular workflow file", res["unsafe"][0]["reason"])
                self.assertEqual(self.fork_tag("v1.1.0"), "")

    def test_markdown_beside_the_workflows_is_inert(self):
        rc, res, asked = self.guard(RuntimeError("never asked"), text="# Workflows\n", name="README.md")
        self.assertEqual((rc, asked, res["unsafe"]), (0, [], []))
        self.assertIn("v1.1.0", res["copied"])

    def test_a_missing_commit_is_never_read_as_no_workflows(self):
        with self.assertRaises(subprocess.CalledProcessError):
            SYNC["tag_triggered_workflows"](str(self.work), "f" * 40)
        self.assertEqual(SYNC["tag_triggered_workflows"](str(self.work), self.c[1]), [])

    def test_a_branch_only_workflow_needs_no_lookup(self):
        rc, res, asked = self.guard(RuntimeError("never asked"),
                                    text="on:\n  push:\n    branches: [main]\n  pull_request:\njobs: {}\n")
        self.assertEqual((rc, asked, res["unsafe"]), (0, [], []))
        self.assertIn("v1.1.0", res["copied"])

    def fork_tag(self, name):
        """The fork's tag object, ``""`` when the fork has no such tag."""
        return subprocess.run(["git", "rev-parse", "--verify", "--quiet", f"refs/tags/{name}"],
                              cwd=self.fork, capture_output=True, text=True, check=False).stdout.strip()

    def test_copies_release_tags_on_fork_main_and_leaves_the_rest(self):
        rc, res = self.copy()
        self.assertEqual(rc, 0)
        self.assertEqual((res["status"], res["copied"], res["pending"]), ("copied", ["v1.0.1"], ["v1.0.2"]))
        self.assertEqual(self.fork_tag("v1.0.1"), self.c[1])
        tags = g(self.fork, "tag", "--list").split()
        self.assertEqual(sorted(tags), ["v1.0.0", "v1.0.1"], "canary and non-release tags stay upstream")

    def test_tags_the_sync_brings_in_are_copied_as_nous_made_them(self):
        g(self.work, "fetch", "-q", "--no-tags", str(self.up), self.c[2])
        rc, res = self.copy(roots=("refs/remotes/origin/main", self.c[2]))
        self.assertEqual((rc, res["copied"]), (0, ["v1.0.1", "v1.0.2"]))
        # The annotated tag object itself, so a clone with both remotes never sees a clash.
        self.assertEqual(self.fork_tag("v1.0.2"), g(self.up, "rev-parse", "refs/tags/v1.0.2"))

    def test_copied_tag_moves_the_image_version_stamp(self):
        # distance.py is what the image build stamps and /api/status reports.
        from scripts.releases.distance import dev_version

        clone = Path(self.tmp.name) / "clone"
        g(Path(self.tmp.name), "clone", "-q", str(self.fork), str(clone))
        self.assertEqual(dev_version(clone), f"1.0.0+1.g{self.c[1][:7]}")
        self.copy()
        g(clone, "fetch", "-q", "--tags", "origin")
        self.assertEqual(dev_version(clone), "1.0.1")

    def test_an_existing_fork_tag_is_never_moved(self):
        g(self.up, "push", "-q", str(self.fork), f"{self.c[0]}:refs/tags/v1.0.1")
        rc, res = self.copy()
        self.assertEqual((rc, res["status"], res["differs"]), (0, "none", ["v1.0.1"]))
        self.assertEqual(self.fork_tag("v1.0.1"), self.c[0])

    def test_a_tag_created_meanwhile_is_rejected_not_forced(self):
        g(self.work, "fetch", "-q", "--no-tags", str(self.up), "refs/tags/v1.0.1:refs/nous-tags/v1.0.1")
        g(self.up, "push", "-q", str(self.fork), f"{self.c[0]}:refs/tags/v1.0.1")
        pushed, rejected = SYNC["push_tags"](str(self.work), "origin", ["v1.0.1"])
        self.assertEqual((pushed, rejected), ([], ["v1.0.1"]))
        self.assertEqual(self.fork_tag("v1.0.1"), self.c[0])

    def test_dry_run_pushes_nothing(self):
        rc, res = self.copy(dry_run=True)
        self.assertEqual((rc, res["status"], res["planned"]), (0, "dry_run", ["v1.0.1"]))
        self.assertEqual(g(self.fork, "tag", "--list").split(), ["v1.0.0"])


FIRES_ON_TAGS = [
    ("on: push", True),
    ("on: [push, create]", True),
    ("on: create", True),
    ("on:\n  push:\n    paths: ['src/**']", True),
    ("on:\n  push:\n    tags: ['v*']", True),
    ("on:\n  push:\n    branches: [main]\n    tags-ignore: ['x*']", True),
    ("on:\n  push:\n    branches: [main]", False),
    ("on:\n  push:\n    branches-ignore: [wip]", False),
    ("on:\n  push:\n    branches:", True),
    ("on:\n  push:", True),
    ("on:\n  push: null\n  pull_request:", True),
    ('"on":\n  push:\n    branches: [main]', False),
    ('"on": [push]', True),
    ("on:\n  pull_request:\n  workflow_dispatch:", False),
]


@pytest.mark.parametrize(("text", "fires"), FIRES_ON_TAGS)
def test_fires_on_tags(text, fires):
    import yaml

    data = yaml.safe_load(text)
    on = data[True] if True in data else data["on"]  # an unquoted on parses as True
    assert SYNC["fires_on_tags"](on) is fires


def test_a_workflow_without_on_is_unreadable():
    with pytest.raises(ValueError):
        SYNC["fires_on_tags"](None)


class BuildResultTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.art = Path(self.tmp.name)

    def build(self, merge="success", plugins="skipped", publish="skipped"):
        return SYNC["build_result"](self.art, merge, plugins, publish, "https://run")

    def test_conflicts_are_reported_with_files(self):
        (self.art / "merge.json").write_text(json.dumps({
            "status": "conflicts", "commits": 103, "cutoff": "abc",
            "conflict_files": [".github/workflows/tests.yml"]}))
        res = self.build()
        self.assertEqual(res["status"], "conflicts")
        self.assertEqual(res["commits"], 103)
        self.assertEqual(res["conflict_files"], [".github/workflows/tests.yml"])
        self.assertEqual(res["surface_regenerates"], [])

    def test_a_snapshot_beside_a_real_conflict_is_passed_through(self):
        snapshot = "tests/fixtures/prompt_surface/surfaces.json"
        (self.art / "merge.json").write_text(json.dumps({
            "status": "conflicts", "commits": 701, "cutoff": "abc",
            "conflict_files": ["gateway/platforms/base.py"], "surface_regenerates": [snapshot]}))
        res = self.build()
        self.assertEqual(res["conflict_files"], ["gateway/platforms/base.py"])
        self.assertEqual(res["surface_regenerates"], [snapshot])

    def test_missing_merge_artifact_fails_instead_of_defaulting(self):
        with self.assertRaises(FileNotFoundError):
            self.build(merge="success")

    def test_failed_merge_job_without_artifact_is_error(self):
        self.assertEqual(self.build(merge="failure")["status"], "error")

    def test_tag_copy_is_reported_without_changing_the_sync_status(self):
        (self.art / "merge.json").write_text(json.dumps({"status": "noop"}))
        (self.art / "tags.json").write_text(json.dumps({"status": "copied", "copied": ["v1.0.6"]}))
        res = self.build()
        self.assertEqual(res["status"], "noop")
        self.assertEqual(res["tags"]["copied"], ["v1.0.6"])

    def test_ready_takes_the_publish_status(self):
        (self.art / "merge.json").write_text(json.dumps({"status": "ready"}))
        (self.art / "publish.json").write_text(json.dumps({"status": "merged", "pr": "9"}))
        res = self.build(plugins="success", publish="success")
        self.assertEqual((res["status"], res["pr"]), ("merged", "9"))

    def test_summary_says_the_label_is_needed_until_the_sync_merges(self):
        reason = "2740 changed files: at or over the 300-file cap, so CI treats the list as unknown"
        (self.art / "merge.json").write_text(json.dumps(
            {"status": "ready", "needs_ci_reviewed": [reason]}))
        (self.art / "publish.json").write_text(json.dumps({"status": "ci_red", "pr": "9"}))
        res = self.build(plugins="success", publish="success")
        self.assertEqual(res["needs_ci_reviewed"], [reason])
        summary = SYNC["result_summary"](res)
        self.assertIn("PR #9 needs the `ci-reviewed` label", summary)
        self.assertIn("2740 changed files", summary.split("```")[0])
        self.assertNotIn("needs the `ci-reviewed` label", SYNC["result_summary"](res | {"status": "merged"}))
        self.assertNotIn("needs the `ci-reviewed` label",
                         SYNC["result_summary"](res | {"needs_ci_reviewed": []}))

    def test_report_downloads_flat_and_uses_the_helper(self):
        report = WORKFLOW.read_text(encoding="utf-8").split("  report:")[1]
        self.assertIn("merge-multiple: true", report)
        self.assertIn("pattern: nous-sync-{merge,plugins,tags,publish}", report)
        self.assertIn("fork_nous_sync.py build-result", report)
        self.assertNotIn("nous-sync-merge/merge.json", report)


if __name__ == "__main__":
    unittest.main()
