from __future__ import annotations

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/fork-agent-image.yml"
HANDOFF = ROOT / ".github/workflows/release-handoff.yml"
DOC = ROOT / "apps/docs/content/en/developer-guide/fork-agent-image.md"
SHA = "1" * 40
# The release scripts and the SBOM/scan action live in switchroom/switchroom
# (tests there cover their behaviour). This repository pins them by commit.
TOOLS_ACTION = "switchroom/switchroom/.github/actions/release-tools@"
# Both registry pushes go through the shared retry of the transient "unknown blob" (switchroom#733).
PUSH_CANDIDATE = '"$RELEASE_TOOLS/push-image-with-retry.py" "$CANDIDATE_IMAGE"'
EVIDENCE_ACTION = "switchroom/switchroom/.github/actions/agent-image-evidence@"
TOOLS = '"$RELEASE_TOOLS/'


def pushes(run: str) -> bool:
    return "docker push" in run or "push-image-with-retry.py" in run


def is_evidence(step: dict) -> bool:
    return str(step.get("uses", "")).startswith(EVIDENCE_ACTION)


def runs_tool(step: dict, script: str) -> bool:
    return f"{TOOLS}{script}" in step.get("run", "")


class ForkImageWorkflowTests(unittest.TestCase):
    def test_both_builds_stamp_the_exact_source_before_building(self) -> None:
        import yaml

        workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        for name in ("preflight", "publish", "queue-build"):
            steps = workflow["jobs"][name]["steps"]
            stamp = next(i for i, step in enumerate(steps)
                         if "scripts/write_install_stamp.py" in step.get("run", ""))
            build = next(i for i, step in enumerate(steps)
                         if str(step.get("uses", "")).startswith("docker/build-push-action@"))
            self.assertLess(stamp, build)
            checkout = next(step for step in steps
                            if str(step.get("uses", "")).startswith("actions/checkout@"))
            # The release identity needs ancestry and tags; a shallow clone stamps "unknown".
            self.assertEqual(checkout.get("with", {}).get("fetch-depth"), 0, name)
            self.assertIn('--commit "$GITHUB_SHA"', steps[stamp]["run"])
            self.assertIn("--update-mechanism external", steps[stamp]["run"])
            self.assertTrue(any('stamp["commit"] == os.environ["EXPECTED_REVISION"]'
                                in step.get("run", "") for step in steps[build + 1:]))

    def test_stamp_step_leaves_the_cached_build_context_unchanged(self) -> None:
        # .dockerignore excludes only root-level __pycache__. Bytecode written
        # into pm/ by the stamp step changed `COPY pm/ pm/` on every build and
        # invalidated every dependency stage after it.
        import os
        import shutil

        import yaml

        workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        for name in ("preflight", "publish", "queue-build"):
            step = next(step for step in workflow["jobs"][name]["steps"]
                        if "scripts/write_install_stamp.py" in step.get("run", ""))
            with tempfile.TemporaryDirectory() as td:
                context = Path(td)
                for tree in ("pm", "hermes_cli", "scripts"):
                    shutil.copytree(ROOT / tree, context / tree,
                                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
                for module in ROOT.glob("*.py"):
                    shutil.copy2(module, context / module.name)
                env = {key: value for key, value in os.environ.items()
                       if not key.startswith(("PYTHON", "GIT_"))}
                env.update({key: str(value) for key, value in step.get("env", {}).items()})
                env["GITHUB_SHA"] = SHA
                git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                       "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false"]
                for args in (["init", "-q"], ["add", "-A"], ["commit", "-qm", "release"],
                             ["tag", "v1.2.3"], ["commit", "-q", "--allow-empty", "-m", "dev"]):
                    subprocess.run([*git, *args], cwd=context, env=env, check=True,
                                   capture_output=True, text=True)
                subprocess.run(["bash", "-c", step["run"]], cwd=context, env=env, check=True,
                               capture_output=True, text=True)
                stamp = json.loads((context / "install-stamp.json").read_text(encoding="utf-8"))
                # /api/status reports baseVersion; a null one reads "unknown" and
                # version-gated clients (Hermes Mobile push pairing) refuse the server.
                self.assertEqual(stamp["baseVersion"], "1.2.3", name)
                self.assertEqual(stamp["distance"], 1, name)
                self.assertEqual(stamp["commit"], SHA, name)
                bytecode = sorted(str(path.relative_to(context)) for path in context.rglob("*.pyc"))
                self.assertEqual(bytecode, [], name)

    def test_publishing_retains_scan_evidence_even_on_failure(self) -> None:
        publish = WORKFLOW.read_text(encoding="utf-8").split("\n  publish:\n", 1)[1]
        self.assertIn("name: Upload publication evidence", publish)
        evidence = publish.split("name: Upload publication evidence", 1)[1].split("name: Upload Fleet handoff", 1)[0]
        self.assertIn("if: always()", evidence)
        for artifact in ("agent-image.spdx.json", "agent-image.attestation.spdx.json", "trivy-image.json", "remote-manifest.json"):
            self.assertIn(artifact, evidence)

    def test_required_files_exist(self) -> None:
        for path in (WORKFLOW, HANDOFF, DOC):
            self.assertTrue(path.is_file(), path)

    def test_image_jobs_run_on_the_docker_image_store_runner(self) -> None:
        # ubuntu-latest moved to 26.04, whose containerd image store gives an
        # exported image ID that differs from the pushed config digest, so the
        # publish job's scanned-image binding fails on it.
        import yaml

        jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
        for name in ("preflight", "publish", "queue-build", "promote"):
            self.assertEqual(jobs[name]["runs-on"], "ubuntu-24.04", name)

    def test_workflow_publishes_main_pushes_and_explicit_main_dispatches(self) -> None:
        import yaml

        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertNotRegex(text, r"(?m)^  pull_request(_target)?:\s*$")
        self.assertNotIn("    paths:", text)
        self.assertIn("type: boolean", text)
        self.assertIn("default: false", text)
        self.assertIn("environment: agent-image-publish", text)
        workflow = yaml.safe_load(text)
        self.assertEqual(sorted(workflow[True]), ["merge_group", "push", "workflow_dispatch"])
        self.assertEqual(workflow[True]["push"], {"branches": ["main"]})
        self.assertEqual(workflow[True]["merge_group"], {"types": ["checks_requested"]})
        preflight = " ".join(workflow["jobs"]["preflight"]["if"].split())
        publish = " ".join(workflow["jobs"]["publish"]["if"].split())
        self.assertEqual(
            publish,
            "needs.detect.outputs.docker == 'true' && "
            "github.repository == 'switchroom/hermes-agent' && "
            "github.ref == 'refs/heads/main' && "
            "(github.event_name == 'push' || "
            "(github.event_name == 'workflow_dispatch' && "
            "github.event.inputs.publish == 'true')) && "
            "needs.prebuilt.outputs.found != 'true' && "
            "!cancelled()",
        )
        self.assertEqual(
            preflight,
            "needs.detect.outputs.docker == 'true' && "
            "github.repository == 'switchroom/hermes-agent' && "
            "github.event_name == 'workflow_dispatch' && "
            "github.event.inputs.publish != 'true'",
        )
        concurrency = workflow["concurrency"]
        self.assertEqual(
            concurrency["group"],
            "fork-agent-image-${{ github.event_name == 'merge_group' && 'queue-' || '' }}${{ github.sha }}",
        )
        self.assertIs(concurrency["cancel-in-progress"], False)
        # A running publish is never cancelled; GitHub replaces only the one
        # pending (superseded, pre-registry) publish job in the group.
        job = workflow["jobs"]["publish"]["concurrency"]
        self.assertEqual(job, {"group": "fork-agent-image-publish", "cancel-in-progress": False})

    def test_publish_waits_for_exact_main_ci_before_registry_write(self) -> None:
        import yaml

        text = WORKFLOW.read_text(encoding="utf-8")
        steps = yaml.safe_load(text)["jobs"]["publish"]["steps"]
        names = [step.get("name", "") for step in steps]
        gate = next(i for i, step in enumerate(steps) if runs_tool(step, "verify-exact-main-ci.py"))
        self.assertIn("--wait", steps[gate]["run"])
        self.assertIn("--timeout-minutes 60", steps[gate]["run"])
        self.assertIn("--interval-seconds 20", steps[gate]["run"])
        login = next(i for i, step in enumerate(steps) if str(step.get("uses", "")).startswith("docker/login-action@"))
        push = next(i for i, step in enumerate(steps) if pushes(step.get("run", "")))
        build = next(i for i, step in enumerate(steps) if str(step.get("uses", "")).startswith("docker/build-push-action@"))
        scan = next(i for i, step in enumerate(steps) if is_evidence(step))
        self.assertLess(build, gate, names)
        self.assertLess(scan, gate, names)
        self.assertLess(gate, login, names)
        self.assertLess(login, push, names)
        for step in steps[:gate]:
            self.assertFalse(pushes(step.get("run", "")), step.get("name"))
            self.assertNotIn("docker/login-action", str(step.get("uses", "")), step.get("name"))
            self.assertNotIn("push-to-registry: true", str(step.get("with", {})), step.get("name"))
        for step in steps[:login]:
            self.assertFalse(str(step.get("uses", "")).startswith("actions/attest-"), step.get("name"))

    def test_workflow_has_least_privilege_boundaries(self) -> None:
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("permissions:\n  contents: read", text)
        self.assertRegex(text, r"(?s)publish:.*?permissions:.*?contents: read.*?packages: write.*?id-token: write")
        self.assertNotIn("pull_request_target", text)
        self.assertNotIn("secrets.", text)

    def test_publish_requires_a_successful_ci_run_for_this_exact_main_sha(self) -> None:
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("Verify exact main image CI gate", text)
        self.assertIn("actions: read", text)
        self.assertIn('"$RELEASE_TOOLS/verify-exact-main-ci.py"', text)
        self.assertIn('--workflow "fork-ci.yml"', text)
        self.assertIn('--workflow-path ".github/workflows/fork-ci.yml"', text)
        self.assertIn('--required-job "Image required checks pass"', text)
        self.assertIn("before registry access", text)
        self.assertNotIn("needs: preflight", text)

    def test_publish_checks_out_the_gate_script_before_running_it(self) -> None:
        text = WORKFLOW.read_text(encoding="utf-8")
        publish = text.split("\n  publish:\n", 1)[1]
        self.assertLess(publish.index("Checkout exact pushed commit"), publish.index("Verify exact main image CI gate"))
        self.assertIn("persist-credentials: false", publish.split("Verify exact main image CI gate", 1)[0])
        self.assertLess(publish.index("Verify exact main image CI gate"), publish.index("Log in to GHCR"))

    def test_preflight_builds_complete_image_and_gates_evidence(self) -> None:
        text = WORKFLOW.read_text(encoding="utf-8")
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("ARG HERMES_IMAGE_IDENTITY=nousresearch/hermes-agent", dockerfile)
        self.assertIn("HERMES_IMAGE_IDENTITY=${{ env.IMAGE_REPOSITORY }}", text)
        self.assertIn('data["image"] == os.environ["EXPECTED_IMAGE_IDENTITY"]', text)
        self.assertEqual(text.count('data["version"] == metadata.version("hermes-agent")'), 3)
        self.assertIn("context: .", text)
        self.assertIn("file: Dockerfile", text)
        self.assertIn("platforms: linux/amd64", text)
        self.assertIn("load: true", text)
        self.assertIn("push: false", text)
        self.assertIn("HERMES_GIT_SHA=${{ github.sha }}", text)
        self.assertIn("/etc/hermes/image-provenance.json", text)
        self.assertEqual(text.count(f"uses: {EVIDENCE_ACTION}"), 3)

    def test_node_source_pin_uses_sha_verified_pm_artifacts(self) -> None:
        dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
        lock_text = (ROOT / "pm/lock.json").read_text(encoding="utf-8")
        lock = json.loads(lock_text)
        node = lock["packages"]["node"]
        vulnerable = "sha256:9e6f9357d371591e32ab6f2d8a26d63bdd0d17c29eee3f4f3e7e454d9634bf73"
        self.assertNotIn(vulnerable, dockerfile + lock_text)
        # Preserve the security floor without rejecting reviewed upstream updates.
        self.assertGreaterEqual(tuple(map(int, node["version"].split("."))), (26, 7, 0))
        self.assertIn(
            f'/v{node["version"]}/node-v{node["version"]}-linux-x64.tar.xz',
            node["artifacts"]["linux-x64"]["url"],
        )
        self.assertTrue(node["artifacts"])
        for artifact in node["artifacts"].values():
            self.assertRegex(artifact["sha256"], r"^[0-9a-f]{64}$")
        self.assertIn("pm", dockerfile)

    def test_publish_promotes_the_scanned_candidate_without_rebuilding(self) -> None:
        text = WORKFLOW.read_text(encoding="utf-8")
        # preflight, publish and the merge-queue build; promote never builds.
        self.assertEqual(text.count("docker/build-push-action@"), 3)
        self.assertNotIn("docker save", text)
        self.assertNotIn("docker load", text)
        self.assertNotIn("agent-image.tar.gz", text)
        self.assertIn("candidate-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}", text)
        self.assertIn(PUSH_CANDIDATE, text)
        self.assertNotIn("docker push", text.split("\n  publish:\n", 1)[1])
        self.assertIn('"$RELEASE_TOOLS/verify-remote-image-config.py"', text)
        self.assertIn("docker buildx imagetools create", text)
        self.assertIn("actions/attest-sbom@c604332985a26aa8cf1bdc465b92731239ec6b9e", text)

    def test_pr_preflight_cannot_push_or_receive_registry_write_credentials(self) -> None:
        text = WORKFLOW.read_text(encoding="utf-8")
        preflight = text.split("\n  publish:\n", 1)[0]
        self.assertNotIn("packages: write", preflight)
        self.assertNotIn("id-token: write", preflight)
        self.assertNotIn("docker/login-action", preflight)
        self.assertFalse(pushes(preflight))

    def test_manual_non_publish_dispatch_runs_the_no_credentials_preflight(self) -> None:
        text = WORKFLOW.read_text(encoding="utf-8")
        preflight = text.split("\n  publish:\n", 1)[0]
        self.assertIn("github.event_name == 'workflow_dispatch'", preflight)
        self.assertIn("github.event.inputs.publish != 'true'", preflight)
        self.assertNotIn("packages: write", preflight)
        self.assertNotIn("id-token: write", preflight)
        self.assertNotIn("docker/login-action", preflight)

    def test_publish_does_not_also_run_the_duplicate_preflight_build_and_scan(self) -> None:
        text = WORKFLOW.read_text(encoding="utf-8")
        preflight = text.split("\n  publish:\n", 1)[0]
        self.assertIn("github.event.inputs.publish != 'true'", preflight)

    def test_promotion_preserves_the_scanned_manifest_digest_at_the_sha_tag(self) -> None:
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn("--prefer-index=false", text)
        self.assertIn('docker buildx imagetools inspect --format \'{{.Manifest.Digest}}\' "$TEST_IMAGE"', text)
        self.assertIn('test "$promoted_digest" = "$digest"', text)

    def test_publish_attests_the_exact_sha_tag_and_digest(self) -> None:
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertIn(PUSH_CANDIDATE, text)
        self.assertNotIn("docker push", text.split("\n  publish:\n", 1)[1])
        self.assertIn('docker buildx imagetools create --prefer-index=false --tag "$TEST_IMAGE" "$immutable_ref"', text)
        self.assertIn("ghcr.io/switchroom/hermes-agent:sha-${{ github.sha }}", text)
        self.assertIn("actions/attest-build-provenance@4d101475d8b20a2381f78447822ac1eab6504dd8", text)
        self.assertIn("actions/attest-sbom@c604332985a26aa8cf1bdc465b92731239ec6b9e", text)
        self.assertIn("steps.publish.outputs.digest", text)
        self.assertIn('"$RELEASE_TOOLS/extract-pushed-image-digest.py"', text)
        self.assertIn('"$RELEASE_TOOLS/emit-agent-image-manifest.py"', text)

    def test_every_external_action_is_sha_pinned(self) -> None:
        for path in (WORKFLOW, HANDOFF):
            text = path.read_text(encoding="utf-8")
            for action in re.findall(r"(?m)^\s*-?\s*uses:\s*([^\s#]+)", text):
                if action.startswith("./"):
                    continue
                self.assertRegex(action, r"^[^@]+@[0-9a-f]{40}$", f"{path.name}: {action}")

    def test_switchroom_release_actions_share_one_pinned_commit(self) -> None:
        # One reviewed Switchroom commit supplies every release script and the
        # evidence action, in both workflows; bumping it is one visible change.
        pins = set()
        for path in (WORKFLOW, HANDOFF):
            for action in re.findall(r"(?m)^\s*-?\s*uses:\s*(switchroom/switchroom/[^\s#]+)", path.read_text(encoding="utf-8")):
                self.assertTrue(action.startswith((TOOLS_ACTION, EVIDENCE_ACTION)), action)
                pins.add(action.rsplit("@", 1)[1])
        self.assertEqual(len(pins), 1, pins)
        self.assertRegex(pins.pop(), r"^[0-9a-f]{40}$")

    def test_release_tools_resolve_before_use_from_the_tools_step_only(self) -> None:
        import yaml

        workflows = {path.name: yaml.safe_load(path.read_text(encoding="utf-8")) for path in (WORKFLOW, HANDOFF)}
        jobs = [(name, job) for name, workflow in workflows.items() for job in workflow["jobs"].values()]
        used = 0
        for name, job in jobs:
            steps = job.get("steps", [])
            tools = [i for i, step in enumerate(steps) if str(step.get("uses", "")).startswith(TOOLS_ACTION)]
            users = [i for i, step in enumerate(steps) if TOOLS in step.get("run", "")]
            if not users:
                continue
            used += len(users)
            self.assertEqual(len(tools), 1, name)
            self.assertEqual(steps[tools[0]].get("id"), "tools", name)
            self.assertNotIn("with", steps[tools[0]], name)
            for i in users:
                self.assertLess(tools[0], i, f"{name}: {steps[i].get('name')}")
                self.assertEqual(steps[i]["env"]["RELEASE_TOOLS"], "${{ steps.tools.outputs.path }}", steps[i].get("name"))
            # No script of this repository stands in for a moved release tool.
            for step in steps:
                self.assertNotRegex(step.get("run", ""), r"python3 scripts/(ci/open_fleet_pin_pr|verify-exact-main-ci|compact-spdx-sbom|emit-image-manifest|extract-image-push-digest|verify-remote-image-config)\.py")
        self.assertGreaterEqual(used, 5)

    def test_publish_skips_every_registry_step_when_superseded(self) -> None:
        import yaml

        steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["publish"]["steps"]
        gate = next(i for i, s in enumerate(steps) if runs_tool(s, "verify-exact-main-ci.py"))
        self.assertEqual(steps[gate].get("id"), "gate")
        self.assertIn("--superseded-ok", steps[gate]["run"])
        for step in steps[gate + 1:]:
            if step.get("if") == "always()":
                self.assertTrue(str(step.get("uses", "")).startswith("actions/upload-artifact@"), step)
                self.assertNotIn("agent-image-manifest.json", str(step.get("with")), step)
                continue
            self.assertIn("steps.gate.outputs.superseded != 'true'", step.get("if", ""), step.get("name"))

    def test_gate_authenticates_github_api_and_publish_job_reads_actions(self) -> None:
        import yaml

        jobs = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]
        gates = [s for j in jobs.values() for s in j.get("steps", []) if runs_tool(s, "verify-exact-main-ci.py")]
        self.assertEqual(len(gates), 1)
        self.assertEqual(gates[0]["env"]["GH_TOKEN"], "${{ github.token }}")
        self.assertEqual(jobs["publish"]["permissions"]["actions"], "read")

    def test_documentation_states_release_boundary_and_handoff(self) -> None:
        text = DOC.read_text(encoding="utf-8").lower()
        for phrase in (
            "intentional",
            "workflow_dispatch",
            "publish: true",
            "fails open",
            "exact selected commit",
            "no manual reviewer prerequisite",
            "image digest",
            "fleet",
            "rollback",
            "does not deploy",
            "does not schedule them",
        ):
            self.assertIn(phrase, text)

    def test_publish_uses_bounded_package_sbom_and_preserves_full_evidence(self) -> None:
        text = WORKFLOW.read_text(encoding="utf-8")
        self.assertEqual(text.count('python3 "$RELEASE_TOOLS/compact-spdx-sbom.py"'), 3)
        self.assertIn("--max-bytes 16777216", text)
        self.assertIn("sbom-path: agent-image.attestation.spdx.json", text)
        self.assertRegex(
            text,
            r"(?s)Upload pre-publication evidence.*?agent-image\.spdx\.json.*?agent-image\.attestation\.spdx\.json",
        )

class ImageEvidenceStepTests(unittest.TestCase):
    """SBOM and critical scan run together but remain two fail-closed gates."""

    def _steps(self, job: str) -> list[dict]:
        import yaml

        return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"][job]["steps"]

    def test_both_jobs_sbom_and_scan_the_built_image_before_any_consumer(self) -> None:
        for job in ("preflight", "publish", "queue-build"):
            with self.subTest(job=job):
                steps = self._steps(job)
                names = [step.get("name", "") for step in steps]
                build = next(i for i, s in enumerate(steps)
                             if str(s.get("uses", "")).startswith("docker/build-push-action@"))
                evidence = [i for i, s in enumerate(steps) if is_evidence(s)]
                self.assertEqual(len(evidence), 1, names)
                evidence = evidence[0]
                step = steps[evidence]
                self.assertNotIn("if", step)
                self.assertNotIn("continue-on-error", step)
                # Same image the build loaded and the runtime checks verified.
                self.assertEqual(steps[build]["with"]["tags"], "${{ env.TEST_IMAGE }}")
                self.assertEqual(step["with"], {
                    "image": "${{ env.TEST_IMAGE }}",
                    "sbom-output": "agent-image.spdx.json",
                    "scan-output": "trivy-image.json",
                })
                self.assertLess(build, evidence, names)
                for i, s in enumerate(steps):
                    if '"$TEST_IMAGE"' in s.get("run", "") and "docker run" in s.get("run", ""):
                        self.assertLess(i, evidence, names)
                compact = next(i for i, s in enumerate(steps) if runs_tool(s, "compact-spdx-sbom.py"))
                self.assertLess(evidence, compact, names)
                self.assertFalse(any("anchore/" in str(s.get("uses", "")) or "aquasecurity/" in str(s.get("uses", ""))
                                     for s in steps), names)

    def test_publication_starts_only_after_sbom_and_scan(self) -> None:
        steps = self._steps("publish")
        names = [step.get("name", "") for step in steps]
        evidence = next(i for i, s in enumerate(steps) if is_evidence(s))
        for i, s in enumerate(steps):
            uses = str(s.get("uses", ""))
            run = s.get("run", "")
            if (uses.startswith(("docker/login-action@", "actions/attest-"))
                    or pushes(run) or runs_tool(s, "verify-exact-main-ci.py")):
                self.assertGreater(i, evidence, names[i])
                if runs_tool(s, "verify-exact-main-ci.py"):
                    self.assertNotIn("if", s, names[i])
                else:
                    # The only permitted condition skips registry steps after
                    # the gate itself reported a superseded (cancelled) sha.
                    self.assertEqual(s.get("if"), "steps.gate.outputs.superseded != 'true'", names[i])


ACTION = ROOT / ".github/actions/fork-detect-changes/action.yml"


class QueueEntryDetectTests(unittest.TestCase):
    """The detect action on a merge_group event, run as the image workflow runs it."""

    def detect(self, files: list[str], scoped: str = "true", status: str = "ahead") -> dict[str, str]:
        import os
        import sys

        import yaml

        with tempfile.TemporaryDirectory() as td:
            bin_dir, out = Path(td) / "bin", Path(td) / "github-output"
            bin_dir.mkdir()
            compare = Path(td) / "compare.json"
            compare.write_text(json.dumps({"status": status, "files": [{"filename": f} for f in files]}))
            calls = Path(td) / "gh-calls"
            # A fake gh: answers only the compare of the queue range and records what it was asked.
            (bin_dir / "gh").write_text(f"#!/bin/sh\necho \"$*\" >> {calls}\ncat {compare}\n")
            (bin_dir / "python3").symlink_to(sys.executable)
            (bin_dir / "gh").chmod(0o755)
            env = {k: v for k, v in os.environ.items() if not k.startswith(("GITHUB_", "PUSH_"))}
            env.update({
                "PATH": f"{bin_dir}:{env.get('PATH', '')}", "GITHUB_OUTPUT": str(out),
                "EVENT_NAME": "merge_group", "REPO": "switchroom/hermes-agent",
                "MERGE_GROUP_RANGE": scoped, "QUEUE_BASE": "a" * 40, "QUEUE_HEAD": "b" * 40,
            })
            run = yaml.safe_load(ACTION.read_text(encoding="utf-8"))["runs"]["steps"][0]["run"]
            subprocess.run(["bash", "-e", "-c", run], cwd=ROOT, env=env, check=True,
                           capture_output=True, text=True)
            lanes = dict(line.split("=", 1) for line in out.read_text().splitlines() if "=" in line)
            lanes["gh"] = calls.read_text() if calls.exists() else ""
            return lanes

    def test_image_workflow_scopes_queue_entries(self) -> None:
        import yaml

        steps = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["detect"]["steps"]
        detect = next(s for s in steps if s.get("uses") == "./.github/actions/fork-detect-changes")
        self.assertEqual(detect["with"]["merge-group-range"], "true")

    def test_a_docs_only_queue_entry_builds_no_image(self) -> None:
        lanes = self.detect(["apps/docs/content/en/guide.md", "README.md", "tests/ci/test_x.py"])
        self.assertEqual(lanes["docker"], "false")
        self.assertIn(f"compare/{'a' * 40}...{'b' * 40}", lanes["gh"])

    def test_a_queue_entry_that_changes_an_image_input_builds(self) -> None:
        self.assertEqual(self.detect(["README.md", "gateway/run.py"])["docker"], "true")

    def test_an_untrusted_queue_range_fails_open(self) -> None:
        self.assertEqual(self.detect(["README.md"], status="diverged")["docker"], "true")
        self.assertEqual(self.detect([f"docs/{i}.md" for i in range(300)])["docker"], "true")

    def test_fork_ci_queue_runs_stay_fail_open(self) -> None:
        # Fork CI uses the same action without the input: its queue run still tests every lane.
        lanes = self.detect(["README.md"], scoped="false")
        self.assertEqual((lanes["docker"], lanes["gh"]), ("true", ""))

    def test_a_skipped_queue_build_leaves_the_push_to_build(self) -> None:
        # The push-side lookup treats a skipped queue build as no prebuild, so publish runs.
        import runpy

        problem = runpy.run_path(str(ROOT / "scripts/ci/fork_image_prebuild.py"))["_build_job_problem"]
        job = {"name": "Build Agent image in the merge queue", "run_id": 5, "run_attempt": 1,
               "head_sha": SHA, "status": "completed", "conclusion": "skipped"}
        self.assertEqual(problem([job], 5, 1, SHA), "the build job is completed/skipped")


if __name__ == "__main__":
    unittest.main()
