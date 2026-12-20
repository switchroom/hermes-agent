from __future__ import annotations

import re
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github/workflows"
WORKFLOW = WORKFLOWS / "release-handoff.yml"
# The opener itself lives in switchroom/switchroom (scripts/open-agent-pin-pr.py,
# tested there) and runs from the pinned release-tools action.
TOOLS_ACTION = "switchroom/switchroom/.github/actions/release-tools@"
DOC = ROOT / "apps/docs/content/en/developer-guide/fork-agent-image.md"


def workflow_text() -> str:
    return WORKFLOW.read_text(encoding="utf-8")


def job_text() -> str:
    return workflow_text().split("\n  pin-fleet:\n", 1)[1].split("\n  watch-pin:\n", 1)[0]


def watch_text() -> str:
    return workflow_text().split("\n  watch-pin:\n", 1)[1]


def jobs() -> dict:
    import yaml

    return yaml.safe_load(workflow_text())["jobs"]


class ReleaseHandoffWorkflowTests(unittest.TestCase):
    def test_required_files_exist(self) -> None:
        for path in (WORKFLOW, DOC):
            self.assertTrue(path.is_file(), path)

    def test_triggers_on_completed_fork_agent_image_runs_for_main_and_catch_up(self) -> None:
        import yaml

        text = workflow_text()
        self.assertRegex(text, r"(?m)^on:\n  workflow_run:\n    workflows: \[\"Fork Agent Image\"\]\n    types: \[completed\]\n    branches: \[main\]\n")
        for forbidden in ("push:", "pull_request:", "pull_request_target"):
            self.assertNotIn(forbidden, text)
        triggers = yaml.safe_load(text)[True]
        self.assertEqual(set(triggers), {"workflow_run", "schedule", "workflow_dispatch"})
        # Catch-up re-runs a handoff that gave up; it takes no input, so nothing typed can choose an image.
        self.assertIsNone(triggers["workflow_dispatch"])
        self.assertEqual(len(triggers["schedule"]), 1)

    def test_job_guards_on_success_main_and_fork_repository(self) -> None:
        guard = jobs()["select"]["if"]
        self.assertIn("github.event.workflow_run.conclusion == 'success'", guard)
        self.assertIn("github.event.workflow_run.head_branch == 'main'", guard)
        # A fork PR can name its branch "main"; only push/dispatch runs from
        # this repository's own code may hand off with the App token.
        self.assertIn("github.event.workflow_run.event != 'pull_request'", guard)
        self.assertIn("github.event.workflow_run.head_repository.full_name == github.repository", guard)
        self.assertIn("github.repository == 'switchroom/hermes-agent'", guard)
        pin = jobs()["pin-fleet"]
        self.assertEqual(pin["needs"], "select")
        self.assertIn("needs.select.outputs.found == 'true'", pin["if"])
        self.assertIn("github.repository == 'switchroom/hermes-agent'", pin["if"])

    def test_handoffs_are_serialized_across_source_shas(self) -> None:
        import yaml

        text = workflow_text()
        self.assertNotIn("group: release-handoff-${{ github.event.workflow_run.head_sha }}", text)
        # Only the pin job is serialized: a catch-up check must never queue behind a handoff's wait.
        self.assertNotIn("concurrency", yaml.safe_load(text))
        self.assertNotIn("concurrency", jobs()["select"])
        self.assertEqual(jobs()["pin-fleet"]["concurrency"], {"group": "release-handoff-fleet", "cancel-in-progress": False})
        # The merge wait runs outside the writer group, so a newer release is never queued behind it.
        self.assertNotIn("concurrency", jobs()["watch-pin"])

    def test_the_writer_returns_once_the_pin_is_armed_and_the_watch_waits_for_the_merge(self) -> None:
        pin, watch = jobs()["pin-fleet"], jobs()["watch-pin"]
        # 25 minutes for an older pin in the merge queue; 12 for this pin's merge, in its own job.
        self.assertEqual(pin["timeout-minutes"], 32)
        self.assertEqual(watch["timeout-minutes"], 18)
        self.assertEqual(pin["outputs"], {"pr-url": "${{ steps.pin.outputs.pr-url }}"})
        opener = next(step for step in pin["steps"] if step.get("id") == "pin")["run"]
        self.assertIn("--phase open", opener)
        self.assertIn("jq -r '.pr_url // empty'", opener)
        self.assertIn('echo "pr-url=$url" >> "$GITHUB_OUTPUT"', opener)
        self.assertEqual(watch["needs"], ["select", "pin-fleet"])
        self.assertIn("needs.pin-fleet.outputs.pr-url != ''", watch["if"])
        self.assertIn("github.repository == 'switchroom/hermes-agent'", watch["if"])
        self.assertEqual(watch["env"]["PIN_PR_URL"], "${{ needs.pin-fleet.outputs.pr-url }}")
        waiter = watch["steps"][-1]["run"]
        self.assertIn("--phase watch", waiter)
        self.assertIn('--pr-url "$PIN_PR_URL"', waiter)
        self.assertIn('--expected-revision "$SOURCE_SHA"', waiter)
        self.assertNotIn("--dry-run", waiter)
        # The workflow expression never lands in the script text: it reaches it only as env.
        self.assertNotIn("${{", waiter)
        self.assertNotIn("${{", opener)

    def test_both_jobs_run_the_same_pinned_release_tools(self) -> None:
        pins = re.findall(r"switchroom/switchroom/\.github/actions/release-tools@([0-9a-f]{40})", workflow_text())
        self.assertEqual(len(pins), 2)
        self.assertEqual(len(set(pins)), 1)

    def test_artifact_is_downloaded_from_the_triggering_run_and_bound_to_its_head_sha(self) -> None:
        for name, job in (("pin-fleet", job_text()), ("watch-pin", watch_text())):
            download = job.split("uses: actions/download-artifact@", 1)[1].split("\n      - name:", 1)[0]
            self.assertIn("run-id: ${{ needs.select.outputs.run-id }}", download)
            self.assertIn("name: agent-image-manifest-${{ needs.select.outputs.sha }}", download)
            self.assertIn("github-token: ${{ github.token }}", download)
            # The script binds the manifest revision to the chosen run's SHA, never main HEAD.
            self.assertIn('--expected-revision "$SOURCE_SHA"', job)
            self.assertEqual(jobs()[name]["env"]["SOURCE_SHA"], "${{ needs.select.outputs.sha }}")
        choose = next(s for s in jobs()["select"]["steps"] if s.get("id") == "choose")
        self.assertEqual(choose["env"]["SOURCE_SHA"], "${{ github.event.workflow_run.head_sha }}")
        self.assertEqual(choose["env"]["SOURCE_RUN_ID"], "${{ github.event.workflow_run.id }}")

    def test_workflow_never_uses_github_sha_or_ref(self) -> None:
        # Under workflow_run these are main HEAD, not the published commit; only comments may mention them.
        code = "\n".join(line for line in workflow_text().splitlines() if not line.lstrip().startswith("#"))
        self.assertNotRegex(code, r"github\.sha\b")
        self.assertNotRegex(code, r"github\.ref\b")

    def test_the_select_job_runs_the_selector_without_credentials_or_secrets(self) -> None:
        # Which run is chosen (and that a run without a manifest pins nothing) is tested on the
        # selector itself: tests/ci/test_fork_release_handoff_select.py.
        select = jobs()["select"]
        self.assertEqual(select["permissions"], {"actions": "read", "contents": "read"})
        checkout, choose = select["steps"]
        self.assertTrue(checkout["uses"].startswith("actions/checkout@"))
        self.assertIs(checkout["with"]["persist-credentials"], False)
        self.assertEqual(choose["run"].strip(), "python3 scripts/ci/fork_release_handoff_select.py")
        self.assertEqual(choose["env"]["GH_TOKEN"], "${{ github.token }}")
        self.assertNotIn("secrets.", str(select))
        for key in ("found", "run-id", "sha", "run-url"):
            self.assertEqual(select["outputs"][key], f"${{{{ steps.choose.outputs.{key} }}}}")
        self.assertNotIn("continue-on-error", workflow_text())

    def test_app_token_is_scoped_to_hermes_fleet_only(self) -> None:
        for job, step in ((job_text(), "name: Open the auto-merging pin PR"), (watch_text(), "name: Wait for the pin PR to merge")):
            token = job.split("uses: actions/create-github-app-token@", 1)[1].split("\n      - name:", 1)[0]
            self.assertIn("app-id: ${{ vars.RELEASE_BOT_APP_ID }}", token)
            self.assertIn("private-key: ${{ secrets.RELEASE_BOT_PRIVATE_KEY }}", token)
            self.assertIn("owner: switchroom", token)
            self.assertRegex(token, r"(?m)^\s+repositories: switchroom\s*$")
            self.assertNotIn("hermes-fleet-private", token)
            self.assertNotIn("hermes-agent", token)
            # The App token is used only by the opener step, never by checkout or download.
            self.assertEqual(job.count("steps.app-token.outputs.token"), 1)
            self.assertIn("GH_TOKEN: ${{ steps.app-token.outputs.token }}", job.split(step, 1)[1])
            # Nothing is checked out, so no credential can persist in a workspace.
            self.assertNotIn("actions/checkout", job)

    def test_workflow_holds_no_write_or_packages_permission(self) -> None:
        text = workflow_text()
        self.assertNotIn("packages:", text)
        self.assertNotIn("id-token:", text)
        self.assertNotIn("write", text.split("\njobs:", 1)[0].split("permissions:", 1)[1].split("\n\n", 1)[0])
        for job in jobs().values():
            self.assertEqual(job["permissions"], {"actions": "read", "contents": "read"})

    def test_app_private_key_is_referenced_only_by_this_workflow(self) -> None:
        for name in ("RELEASE_BOT_PRIVATE_KEY", "RELEASE_BOT_APP_ID"):
            holders = sorted(p.name for p in WORKFLOWS.glob("*.y*ml") if name in p.read_text(encoding="utf-8"))
            self.assertEqual(holders, [WORKFLOW.name], name)

    def test_image_publishing_workflow_still_carries_no_secrets(self) -> None:
        self.assertNotIn("secrets.", (WORKFLOWS / "fork-agent-image.yml").read_text(encoding="utf-8"))

    def test_every_external_action_is_sha_pinned(self) -> None:
        text = workflow_text()
        actions = re.findall(r"(?m)^\s*-?\s*uses:\s*([^\s#]+)", text)
        self.assertGreaterEqual(len(actions), 3)
        for action in actions:
            self.assertRegex(action, r"^[^@]+@[0-9a-f]{40}$", action)
        self.assertIn("actions/download-artifact@3e5f45b2cfb9172054b4087a40e8e0b5a5461e7c", text)
        self.assertIn("actions/create-github-app-token@fee1f7d63c2ff003460e3d139729b119787bc349", text)

    def test_pin_step_runs_the_script_with_auto_merge_and_source_run(self) -> None:
        job = job_text()
        pin = job.split("name: Open the auto-merging pin PR", 1)[1]
        self.assertIn('python3 "$RELEASE_TOOLS/open-agent-pin-pr.py"', pin)
        self.assertIn("RELEASE_TOOLS: ${{ steps.tools.outputs.path }}", pin)
        self.assertIn('--source-run-url "$SOURCE_RUN_URL"', pin)
        self.assertIn("--fleet-repo switchroom/switchroom", pin)
        self.assertNotIn("--dry-run", pin)
        tools = job.split("name: Fetch pinned Switchroom release tools", 1)[1].split("\n      - name:", 1)[0]
        self.assertRegex(tools, r"uses: switchroom/switchroom/\.github/actions/release-tools@[0-9a-f]{40}")
        self.assertNotIn("if:", tools)
        self.assertLess(job.index(TOOLS_ACTION), job.index("name: Open the auto-merging pin PR"))

    def test_documentation_describes_the_fleet_handoff(self) -> None:
        text = DOC.read_text(encoding="utf-8")
        section = text.split("## Fleet handoff", 1)[1]
        for needle in (
            "release-handoff.yml",
            "workflow_run",
            "hermes-release-bot",
            "release/pin-agent-",
            "release/agent-image-manifest.json",
            "auto-merge",
            "25 minutes",
            "12 minutes",
            "head_sha",
            "--dry-run",
            "catch-up",
        ):
            self.assertIn(needle, section, needle)


if __name__ == "__main__":
    unittest.main()
