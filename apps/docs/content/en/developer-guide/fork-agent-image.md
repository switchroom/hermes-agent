# Fork Agent image publication

This fork packages the complete Hermes Agent runtime from its existing root `Dockerfile`. It does not maintain a selected-path copy of upstream source.

## Boundaries

- Pull requests never build or publish this image. Merge-queue entries build and scan it and push only a candidate tag after their queue CI proof; publication (the `sha-` tag, attestations and the Fleet manifest) happens only on `main` (see below).
- Publication is automatic and intentional: every push to `main` that can change the image (detect decides; docs, tests, website and CI-only pushes skip) builds, scans, and publishes that exact selected commit after the image CI gate is green. No one dispatches it. `workflow_dispatch` on `main` with `publish: true` stays for replays, and a `publish: false` dispatch runs only the credential-free preflight. A dispatch, a forced checkout, or an unreadable diff fails open (`docker=true`).
- One publish job runs at a time and is never cancelled. While it runs, GitHub keeps only the newest waiting publish, so a superseded main commit is dropped before it touches the registry. When a commit's `CI` run was cancelled because `main` moved past it, the gate ends that publish successfully without any registry access (`superseded=true`) and the newer commit publishes instead.
- Publication is accepted only for an exact selected commit on `main`.
- Publication has no manual reviewer prerequisite. It requires the `Image required checks pass` job from the newest `CI` push run for this exact `main` SHA and its current attempt. The gate waits up to 30 minutes, polling every 20 seconds, before any registry credential is used. Missing, skipped, failed, cancelled, duplicate or stale job proof blocks publication. A rerun cannot borrow success from an earlier attempt.
- The image aggregate reuses the existing CI results for surfaces this fork ships: Python unit tests, JS tests for the bundled web/TUI, lint, dependency/security checks and source guards. Native installation, OS-specific tests, Windows installers, bootstrap installers, Desktop E2E, icon freshness, and the documentation site are upstream product surfaces. The fork does not schedule them, including on an upstream sync. No tests are disabled or marked `continue-on-error`. Upstream gates are unchanged in upstream's own repository.
- Publication additionally requires the image's own runtime checks and critical-vulnerability scan to pass; a green `CI` run alone does not publish.
- The workflow publishes only `ghcr.io/switchroom/hermes-agent:sha-<commit>` and does not create `latest`.
- This workflow does not deploy containers, update Fleet, mutate profile state, or migrate production.

## Built in the merge queue, promoted on main

The merge queue tests one commit per entry and then fast-forwards `main` to that very commit (method MERGE: the push SHA is the `merge_group` head SHA). So the image is built while the queue tests the commit, not after the merge:

- **Queue (`queue-build`, `merge_group` only).** Builds, runtime-checks, SBOMs and scans the queue commit with the same steps as `publish`, in parallel with the queue's `Fork CI`. Before any registry access it waits for that exact commit's queue CI proof (`scripts/ci/fork_image_prebuild.py wait-for-queue-ci`: the newest queue `Fork CI` run completed `success` with both aggregate jobs and every lane green, the proof `fork_push_reuse.py` gives the push run). Only then does it push the image under a `candidate-<run-id>-<run-attempt>` tag, verify the remote config digest against the scanned image ID, and upload `agent-image-prebuild-<sha>` (`prebuild.json` with the digest and image ID, the SBOMs, the scan). It writes no `sha-` tag, no attestation and no manifest, has no OIDC or attestation permission and does not use the `agent-image-publish` environment. A failed, cancelled or ejected entry ends before the push, so nothing reaches the registry.
- **Push (`prebuilt`, then `promote`).** `prebuilt` (read-only) finds the queue image run of the exact pushed SHA and waits up to 25 minutes while it is still pushing. `promote` runs only when that run concluded `success`, its queue build job succeeded, its artifact exists and the queue CI proof still holds. In the protected environment it checks `prebuild.json` against the commit and run, re-verifies the queue CI proof before logging in, re-verifies the remote config digest, tags the digest `sha-<commit>` without rebuilding, attests provenance and the package SBOM, and uploads the same `agent-image-manifest-<sha>` artifact. Release Handoff downloads it from this run as before.
- **Fallback.** Any doubt (an admin push, a dispatch, a failed or missing queue build, an API error) leaves `promote` skipped and runs `publish`, which builds on the push behind the exact-SHA push CI gate exactly as before.

Queue builds read main's Docker layer cache but never write it (a cache written from a `gh-readonly-queue` ref is visible to that ref alone). `fork-agent-image-cache.yml` refreshes main's cache on each image-affecting push, off the release path.

## Evidence and provenance

The preflight job builds the complete image, verifies `/etc/hermes/image-provenance.json` contains the workflow commit, fork image identity, and installed runtime version, runs the Hermes version command, emits a full file-level SPDX JSON image SBOM, derives a bounded package-level SPDX document for GitHub attestation, and fails on fixable critical vulnerabilities. The evidence artifact retains both SPDX documents for review. The package-level document preserves every package identity and package/document dependency relationship while removing file and snippet records, relationships involving removed elements, and package-internal file-derived fields (`hasFiles`, `packageVerificationCode`, and `licenseInfoFromFiles`). It filters `documentDescribes` to retained packages, marks packages `filesAnalyzed: false`, recursively rejects any surviving removed-element ID, and remains within GitHub's 16 MiB attestation limit.

The protected publish job builds, runtime-checks, SBOMs, and scans its own trusted `linux/amd64` candidate without any registry credential (its base images are public), then verifies the successful image aggregate for the exact pushed `main` SHA, and only then logs in to GHCR. Other surfaces' CI may still be running or have failed; the image aggregate itself must have passed. It pushes that image once under a unique `candidate-<run-id>-<run-attempt>` tag, captures the digest printed by that push (never by resolving a mutable tag), verifies the remote OCI manifest config digest against the locally scanned Docker image ID, and uses an immutable `repository@sha256:...` reference for metadata-only SHA-tag promotion. GitHub-signed build-provenance and package-SBOM attestations are emitted for that resulting digest. Multi-architecture publication is intentionally deferred until it can preserve this same build-once promotion guarantee.

The scan, exact-candidate verification, and CI gate are automated release prerequisites. They do not authorize deployment.

## Where the release tooling lives

The release scripts are not in this repository. They live in `switchroom/switchroom`, next to the Fleet code that reads the manifest, and their tests run there: the exact-main CI gate (`scripts/verify-exact-main-ci.py`), SBOM compaction (`scripts/compact-spdx-sbom.py`), the push digest, remote-config and manifest helpers, the pin-PR opener (`scripts/open-agent-pin-pr.py`), and the SBOM/critical-scan action (`.github/actions/agent-image-evidence`). Both workflows here call them through `switchroom/switchroom/.github/actions/release-tools@<commit>`, which exposes that commit's `scripts/` directory as `RELEASE_TOOLS`, and `.../agent-image-evidence@<commit>`. Both use one pinned 40-hex commit, never a branch, so a job runs exactly the reviewed bytes. The gate, build, scan, login, push and attestation steps, their order, and their conditions stay in this repository's workflow, where `tests/ci/test_fork_image_workflow.py` guards them.

To change a release script, merge the change in `switchroom/switchroom` first, then bump the one pinned commit in `fork-agent-image.yml` and `release-handoff.yml` in a single PR here.

## Fleet handoff

A successful publication emits `agent-image-manifest.json` containing:

- the public image repository;
- the exact source revision;
- the registry image digest;
- the immutable `repository@sha256:...` image reference.

Fleet must consume the image digest from this manifest. It must not consume the SHA tag as its parent reference.

The hand-off to Fleet is automatic. `.github/workflows/release-handoff.yml` runs on `workflow_run` when a "Fork Agent Image" run for `main` completes successfully. It never builds or publishes anything: it downloads the `agent-image-manifest-<sha>` artifact of the triggering run by run ID, mints a short-lived token for the GitHub App `hermes-release-bot` scoped to `switchroom/switchroom` only, and runs the pin-PR opener (`scripts/open-agent-pin-pr.py` from the pinned `switchroom/switchroom` release tools), which:

- validates the manifest (schema 1, repository `ghcr.io/switchroom/hermes-agent`, a 40-hex `revision` equal to the triggering run's `head_sha`, a `sha256` digest, and `immutable_ref == repository@digest`); a `workflow_run` job sees `github.sha` as the current `main` HEAD, so the workflow binds every step to `github.event.workflow_run.head_sha` and `.id` instead;
- waits up to 25 minutes for other open Agent pin PRs from the Fleet repository into `main` to close before choosing the branch base. An earlier PR may still be running checks after its handoff finished. If the wait expires, the job stops before writing; catch-up (below) hands the newest image off once that PR has merged or closed.
- reads `release/agent-image-manifest.json` on Fleet `main` and skips both an identical manifest and an incoming revision that is an ancestor of the pinned Agent. A new digest for the same revision follows the normal pin flow. A failed comparison or divergent history stops the job before writing.
- otherwise creates branch `release/pin-agent-<short sha>` from hermes-fleet `main`, commits the manifest through the contents API as `release: pin Agent <short> (<digest12>)`, opens a PR titled `release: pin Agent <short>` (body: revision, digest, immutable ref, source run URL), and arms squash auto-merge with `gh pr merge --auto --squash`. hermes-fleet's required checks remain the merge gate;
- runs one Fleet handoff at a time and waits up to 12 minutes for its own PR to merge. If strict `main` makes an open PR `BEHIND`, it calls GitHub's update-branch REST operation, observes the resulting new head, and waits for its protection/check state and merge. It never force-pushes or bypasses protection;
- retries bounded, idempotent reads on rate-limit, 5xx, and network failures. Ambiguous branch, contents, PR, and auto-merge writes are reconciled by reading the expected branch base, exact manifest content, or matching open PR rather than replayed blindly;
- fails closed when the branch already exists with different content (a half-finished or foreign branch of the same name is never built upon), when several PRs are open from the branch, a refreshed head changes the exact pin, or protection fails. If hermes-fleet's checks are still running when the 12-minute wait ends, the job succeeds with a notice as long as the PR is still open, auto-merge is armed and its head carries the exact pin; it fails when the PR was closed, auto-merge is not armed, or the content changed.

Catch-up: the same workflow also runs every 10 minutes (`schedule`) and on demand (`workflow_dispatch`, no inputs). Its `select` job (`scripts/ci/fork_release_handoff_select.py`) finds the newest successful "Fork Agent Image" run on `main` that uploaded a manifest and hands it to the same pin job when Fleet `main` pins an older ancestor of it. It does nothing while another Release Handoff run is queued or running, while any Agent pin PR is open, or when Fleet already pins that revision or a descendant, so a handoff that gave up behind an earlier pin, or on a GitHub outage, is retried without a hand step and never beside a second open pin. A Fleet pin that is not an ancestor of fork `main` fails the check, so a real stall stays red. Only the pin job holds the `release-handoff-fleet` concurrency group.

When "Fork Agent Image" succeeded but its `publish` job was skipped (`publish: false`, a superseded commit, or detect decided the push could not change the image), no manifest artifact exists; the handoff job then ends successfully with a notice and pins nothing. The App private key (`RELEASE_BOT_PRIVATE_KEY`) and app ID (`RELEASE_BOT_APP_ID`) are referenced only by this workflow. Its job holds no `packages` permission and runs no pull-request code, so the key is never present in a job that can write the registry. The script accepts `--dry-run` for local rehearsal against a real manifest: it performs every read and prints every write without performing it.

## Rollback

Rollback selects a previously reviewed `agent-image-manifest.json` and restores the prior image digest in Fleet. Rebuilding an old tag is not rollback. Publishing this Agent image alone does not deploy or restart any Fleet profile.

Ordinary fork CI runs the unit-test call only. It does not run native installation, upgrade, or other-OS suites. Upstream keeps those in its own repository.
