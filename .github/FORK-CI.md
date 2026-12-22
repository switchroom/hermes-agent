# Fork CI and release (switchroom/hermes-agent)

Rule: **fork behaviour lives in fork-only files; upstream workflow files stay as Nous ships them.**
A Nous sync then never conflicts with fork CI policy. Where the fork must not run an upstream
workflow, it is disabled by name instead of edited: `scripts/ci/fork_disabled_workflows.txt`, applied
with `python3 scripts/ci/disable_fork_upstream_workflows.py` (needs `gh` admin).

## Fork-only files

| File | Role |
|---|---|
| `workflows/fork-ci.yml` | The orchestrator (`Fork CI`). Replaces upstream `ci.yaml`. Required checks `All required checks pass` and `Image required checks pass` come from here. |
| `workflows/fork-label-rerun.yml` | `ci-reviewed` label rerun. Replaces upstream `label-rerun.yml`. |
| `workflows/fork-lint-baseline.yml` | Saves the main lint baseline cache on every main push (the lint lane may be skipped on a reused push). |
| `workflows/fork-agent-image.yml` | Build, scan, gate, publish and attest the Agent image. The merge queue builds and scans it; the push promotes that digest (`scripts/ci/fork_image_prebuild.py`). |
| `workflows/fork-agent-image-cache.yml` | Refreshes main's Docker layer cache for the queue build; publishes nothing. |
| `workflows/release-handoff.yml` | Opens the Fleet pin PR from the published manifest; a 10-minute catch-up re-runs a handoff that gave up. |
| `workflows/review-labels.yml`, `installer-tests.yml`, `test-durations-merge.yml` | Fork review gate, installer tests, duration cache merge. |
| `scripts/ci/ci_policy.py`, `fork_push_reuse.py`, ... | Selection policy and the merge-queue proof lookup. |
| `scripts/ci/fork_queue_reuse.py` | Merge-queue runs skip the Python test lane when the identical tree already passed it. |
| `scripts/ci/upstream_ancestry_guard.py` | `Nous upstream ancestry` job: a queue entry that would squash a Nous sync fails (commit graph only; the hard gate), and main, nightly and dispatch runs alert (never fail) when the latest sync's upstream commit is not an ancestor. Syncs must land as true merges: queue method MERGE. |
| `scripts/ci/fork_nous_edit_ratchet.py` | Step in `fork-repo-guards.yml` (PRs): fails when the PR raises the number of edited Nous product files (modified or deleted against the merge base with NousResearch main; tests, contributors, doc folders, top-level and README/AGENTS-type Markdown and lockfiles excluded; skills count), unless the PR body names a Nous issue or PR (`NousResearch/hermes-agent#<n>`). Edit the body and re-run the job. A Nous sync moves the merge base and is not compared. |

## Merge to image: before and after

Before (measured 9 Dec, 20.6 min image):

```mermaid
flowchart LR
  PR[PR CI] --> MQ[merge_group CI 19.5m]
  MQ --> M((main = queue commit))
  M --> PUSH[push CI 17.7m<br/>same SHA, re-runs everything]
  M --> IMG[Fork Agent Image<br/>build+scan 6m, then WAITS for push CI]
  PUSH -. gate: Image required checks pass .-> IMG
  IMG --> HO[Release Handoff<br/>pin PR, waited for Fleet merge ~13m in the writer group]
  HO --> FL[Fleet pin PR CI, then Fleet image]
```

After:

```mermaid
flowchart LR
  PR[PR CI] --> MQ[merge_group Fork CI 19.5m]
  MQ --> M((main = queue commit))
  M --> PUSH[push Fork CI<br/>fork_push_reuse.py finds the green queue run of this SHA<br/>detect + guards only, expected ~2m]
  M --> IMG[Fork Agent Image<br/>build+scan 6m]
  PUSH -- gate green in ~2m --> IMG
  M --> LB[fork-lint-baseline<br/>cache only, off critical path]
  IMG --> HO[Release Handoff pin-fleet<br/>supersedes an older unqueued pin, returns once armed]
  HO --> FL[Fleet pin PR CI, then Fleet image]
  HO -.-> WP[watch-pin<br/>Fleet merge wait, outside the writer group]
  NIGHT[nightly Fork CI, full] -. backstop, refreshes caches and durations .-> M
```

Why the proof is safe: GitHub's merge queue fast-forwards `main` to the very commit it tested, so
the push SHA equals the `merge_group` run's `head_sha`. `fork_push_reuse.py` reuses it only when
that exact SHA has a finished green `merge_group` run of `fork-ci.yml` in this repository on a
`gh-readonly-queue/main/` branch, its newest attempt has no failed or unfinished job, both aggregate
jobs succeeded, and the Python test, lint and JS lanes each ran. Anything else (admin push, no queue
run, partial run, API error) runs the full selection as before. The image workflow is unchanged:
it still gates publication on the exact-SHA push run's `Image required checks pass` job through the
pinned `verify-exact-main-ci.py`, so provenance stays bound to the main SHA. Nothing in the
build, scan, attestation or publish steps changed.

Queue runs skip one lane on the same kind of proof. A queue commit whose tree is byte-identical to a
tree that already passed the Python tests does not run the sixteen shards again
(`fork_queue_reuse.py`, about 9 minutes instead of 21 to 24, and about 230 runner-minutes less). The
proof is the PR's own run when main has not moved since it ran, or an earlier queue run of the same
tree. It must be a recent green same-repository run of `fork-ci.yml`; the commit it tested (the one
GitHub loaded its reusable workflows from) must have exactly the queue commit's tree; every test shard
and both aggregate jobs must be green; and a queue entry that changes `.github/` never reuses a PR
run. Lint, JS, catalog, remote-backend, guard and ancestry jobs still run in the queue. The push that
follows looks the same proof up again before it reuses the queue run. Main has to stand still between
the PR's run and its queue entry for the trees to match. Replayed over 20 December, when main moved
under most PRs, 2 of 13 queue runs would have reused. The four entries queued alone on 19 and 20
December all had the PR's tree; three changed nothing under `.github/` (the fourth was a Nous sync,
which always runs in full).

The image is built in the merge queue, beside the queue's Fork CI (`queue-build` in
`fork-agent-image.yml`). It pushes a candidate tag only after the queue CI proof of its exact
commit; on the push, `promote` tags, attests and hands off that digest instead of building again.
Before, the push build took 6 to 16 minutes after the merge (and queued behind the previous
publish); promotion takes about a minute once the queue build has pushed. Without a green queue
build the push builds as before.

Release Handoff starts about 1 s after the image run completes. Its writer job (`pin-fleet`,
`open-agent-pin-pr.py --phase open`) now returns once the pin is armed, after closing an older open pin
the new revision contains unless that pin is queued (an armed green pin gets a bounded wait and a
merge nudge, then is superseded); the 12-minute wait for the Fleet
merge runs in `watch-pin`, outside the one-writer group, so the next release no longer queues behind it.

## Urgent releases

The fleet rolls new images at most once an hour, latest image wins. A fix that must not wait
carries the `release:urgent` label on its PR here, before or when it merges. Nothing in this
repository reads it, and nothing here changed for it: the Release Handoff opens the Fleet pin PR
as usual, Fleet's `release-urgency.yml` copies the label onto that pin PR when the pinned
revision holds a merged `release:urgent` PR that Fleet's current pin lacks, and the Fleet image
handoff lists it as `fleet.urgent_changes`. The host roller then rolls that candidate at once,
skipping only the hourly batching; freeze, halt, in-flight, failed-digest and downgrade checks
still apply. Label the PR before its pin PR opens (about when its image publishes); a label
added after that is not carried.

## Fork copies of upstream CI files

No upstream workflow, action or `.github/scripts` file is edited in place. Where the fork needs its
own runners, shards, outputs or steps, it runs a fork-only copy and `fork-ci.yml` calls the copy. The
upstream file stays byte-identical to Nous, so a Nous sync cannot conflict in it. Pairs live in
`scripts/ci/fork_ci_copies.json`:

| Upstream file (untouched) | Fork copy (what runs here) | What the copy carries |
|---|---|---|
| `workflows/tests.yml` | `workflows/fork-tests.yml` | Hosted runners, 16 slices, duration-cache slicing, upgrade partitions, nightly cache refresh, one quiet re-run of a failed slice's failing files (`scripts/ci/fork_rerun_failed_tests.py`). |
| `workflows/js-tests.yml` | `workflows/fork-js-tests.yml` | `checks` + three `ui` shards on 4-core runners, two-process cap, Nous-sync lint base. |
| `workflows/lint.yml` | `workflows/fork-lint.yml` | Hosted runner; the ratchet runs `python scripts/check` with `CI_PR_HEAD_REPOSITORY`. |
| `workflows/repo-guards.yml` | `workflows/fork-repo-guards.yml` | Hosted runner, `critical_findings` output for the review gate, install-hook scan, instruction-file guard. |
| `workflows/osv-scanner.yml` | `workflows/fork-osv-scanner.yml` | `workflow_call` only, for dependency PRs. The upstream file keeps the weekly schedule. |
| `workflows/catalog-tests.yml`, `remote-backends.yml` | `workflows/fork-catalog-tests.yml`, `fork-remote-backends.yml` | Hosted runner (and a longer file timeout for catalog tests). |
| `actions/detect-changes/action.yml` | `actions/fork-detect-changes/action.yml` | Fork lane outputs and the fork changed-file helpers. |
| `scripts/run-workspace-checks.mjs` | `scripts/fork-run-workspace-checks.mjs` | `--skip` and `WORKSPACE_CHECK_CONCURRENCY`, used by `fork-js-tests.yml`. |

The upstream reusable workflows above have no caller on the fork, so they never start here.
`catalog-dead-repos.yml` is upstream-only (its job is gated on the Nous repository) and is in the
disabled list.

Job ids and job names in a copy must stay the same as upstream's: check names are
`<Fork CI job> / <called job>`, and the selection policy, CI budgets and push-reuse proof read them.

**When Nous changes one of these files** the sync merges clean, and the change does not reach the
fork until it is ported to the copy. The sync reports the copies to look at
(`fork_copies_to_review` in the result and a line in the sync PR body). It is a follow-up, never a
blocker.

## Superseded merge-queue runs

When the queue drops or rebuilds an entry it starts a new `merge_group` run for each rebuilt entry
and leaves the old run going to the end, holding its hosted runners. On 20 Dec (Melbourne) such
runs kept going for about 860 runner-minutes after their entry was rebuilt, while the rebuilt
entries waited for runners. A `concurrency` group cannot be keyed on the PR number (Actions
expressions cannot cut it out of `gh-readonly-queue/<base>/pr-<N>-<sha>`), so the first step of
`detect` does it through the API: `scripts/ci/fork_queue_supersede.py` cancels the older unfinished
`merge_group` runs of `fork-ci.yml` for the same base and PR on another commit. Push, release,
nightly, dispatch and PR runs are never touched. A cancelled run cannot pass: its gate fails on the
cancelled jobs and `fork_push_reuse.py` accepts only a completed `success` run. The step is
advisory (`continue-on-error`). An entry that leaves the queue and is not rebuilt keeps its run
until the PR is queued again.
