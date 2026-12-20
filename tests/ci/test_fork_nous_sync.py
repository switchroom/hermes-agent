"""Fork-only: scripts/ci/fork_nous_sync.py and .github/workflows/fork-nous-sync.yml."""

from __future__ import annotations

import json
import runpy
import subprocess
import tempfile
import unittest
from pathlib import Path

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
        self.assertEqual(g(self.repo, "rev-parse", "HEAD"), before)
        self.assertEqual(g(self.repo, "status", "--porcelain"), "")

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

    def test_label_gated_upstream_files_are_named_but_ci_scripts_are_not(self):
        # .pth and the MCP catalog keep ci-reviewed for every PR, the sync's own included; a
        # scripts/ci change alone does not (ci_policy). The sync reports, never labels itself.
        g(self.repo, "checkout", "-q", "up")
        for path in ("optional-mcps/new.yaml", "pkg/evil.pth", "scripts/ci/helper.py"):
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / path).write_text("x\n")
        g(self.repo, "add", "-A")
        g(self.repo, "commit", "-qm", "upstream")
        g(self.repo, "checkout", "-q", "main")
        res = self.run_merge()
        self.assertEqual(res["status"], "ready")
        self.assertEqual(res["needs_ci_reviewed"], ["optional-mcps/new.yaml", "pkg/evil.pth"])
        body = SYNC["pr_body"](res, "https://run")
        self.assertIn("Needs the `ci-reviewed` label", body)
        self.assertIn("`pkg/evil.pth`", body)
        self.assertNotIn("scripts/ci/helper.py", body)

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

    def run_arm(self, queue, put_fails_on=None, others=None, rs=None):
        rs = rs or self.RS
        g_ = SYNC["arm"].__globals__
        saved = {k: g_[k] for k in ("gh_json", "run", "put_ruleset", "find_queue_ruleset", "queued_prs")}
        puts = []
        views = iter([{"state": "MERGED"}])

        def put(repo, rid, body):
            puts.append(SYNC["queue_method"](body))
            if put_fails_on and len(puts) == put_fails_on:
                raise RuntimeError("boom")

        def fake_json(args, check=True):
            if args[:2] == ["pr", "list"]:
                return others or []
            return next(views)

        g_.update(gh_json=fake_json, run=lambda *a, **k: None, put_ruleset=put,
                  find_queue_ruleset=lambda repo: rs, queued_prs=lambda repo: queue)
        out = Path(tempfile.mkdtemp()) / "arm.json"
        try:
            SYNC["arm"]("r/r", 7, "abc", str(out), 1, 0, sleep=lambda s: None)
        finally:
            g_.update(saved)
        return json.loads(out.read_text()), puts

    def test_directly_queued_pr_without_auto_merge_blocks_the_flip(self):
        res, puts = self.run_arm(queue=[368])
        self.assertEqual(res["status"], "queue_busy")
        self.assertEqual(puts, [])

    def test_own_queue_entry_is_not_busy(self):
        res, puts = self.run_arm(queue=[7])
        self.assertEqual(res["status"], "merged")
        self.assertEqual(puts, ["MERGE", "SQUASH"])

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
        self.assertFalse(res.get("status") == "green")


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

    def test_publish_deadlines_fit_inside_their_step_and_job_timeouts(self):
        # A step or job killed mid-arm skips the script's result write and ruleset restore, so
        # every script deadline must end before its step, and every step before the job.
        import re

        import yaml

        job = yaml.safe_load(self.text)["jobs"]["publish"]
        steps = {s.get("id"): s for s in job["steps"]}

        def minutes(step, flag):
            return int(re.search(rf"{flag} (\d+)", steps[step]["run"]).group(1))

        wait = minutes("ci", "--timeout-min")
        arm = minutes("arm", "--merge-timeout-min") + minutes("arm", "--busy-timeout-min")
        self.assertLess(wait, steps["ci"]["timeout-minutes"])
        self.assertLess(arm, steps["arm"]["timeout-minutes"])
        self.assertLess(steps["ci"]["timeout-minutes"] + steps["arm"]["timeout-minutes"],
                        job["timeout-minutes"])
        # The run ahead of the sync and its own (max_entries_to_build=2), up to 75 minutes each.
        self.assertGreaterEqual(minutes("arm", "--merge-timeout-min"), 2 * 75)

    def test_merge_is_armed_as_a_merge_commit_on_the_exact_head(self):
        script = (ROOT / "scripts/ci/fork_nous_sync.py").read_text(encoding="utf-8")
        self.assertIn('"--auto", "--merge"', script)
        self.assertIn('"--match-head-commit", head', script)
        self.assertIn("finally:", script)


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

    def test_missing_merge_artifact_fails_instead_of_defaulting(self):
        with self.assertRaises(FileNotFoundError):
            self.build(merge="success")

    def test_failed_merge_job_without_artifact_is_error(self):
        self.assertEqual(self.build(merge="failure")["status"], "error")

    def test_ready_takes_the_publish_status(self):
        (self.art / "merge.json").write_text(json.dumps({"status": "ready"}))
        (self.art / "publish.json").write_text(json.dumps({"status": "merged", "pr": "9"}))
        res = self.build(plugins="success", publish="success")
        self.assertEqual((res["status"], res["pr"]), ("merged", "9"))

    def test_summary_says_the_label_is_needed_until_the_sync_merges(self):
        (self.art / "merge.json").write_text(json.dumps(
            {"status": "ready", "needs_ci_reviewed": ["optional-mcps/new.yaml"]}))
        (self.art / "publish.json").write_text(json.dumps({"status": "ci_red", "pr": "9"}))
        res = self.build(plugins="success", publish="success")
        self.assertEqual(res["needs_ci_reviewed"], ["optional-mcps/new.yaml"])
        summary = SYNC["result_summary"](res)
        self.assertIn("PR #9 needs the `ci-reviewed` label", summary)
        self.assertIn("`optional-mcps/new.yaml`", summary)
        self.assertNotIn("needs the `ci-reviewed` label", SYNC["result_summary"](res | {"status": "merged"}))
        self.assertNotIn("needs the `ci-reviewed` label",
                         SYNC["result_summary"](res | {"needs_ci_reviewed": []}))

    def test_report_downloads_flat_and_uses_the_helper(self):
        report = WORKFLOW.read_text(encoding="utf-8").split("  report:")[1]
        self.assertIn("merge-multiple: true", report)
        self.assertIn("pattern: nous-sync-{merge,plugins,publish}", report)
        self.assertIn("fork_nous_sync.py build-result", report)
        self.assertNotIn("nous-sync-merge/merge.json", report)


if __name__ == "__main__":
    unittest.main()
