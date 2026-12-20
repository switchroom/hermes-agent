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
| `workflows/fork-agent-image.yml` | Build, scan, gate, publish and attest the Agent image. |
| `workflows/release-handoff.yml` | Opens the Fleet pin PR from the published manifest. |
| `workflows/review-labels.yml`, `installer-tests.yml`, `test-durations-merge.yml` | Fork review gate, installer tests, duration cache merge. |
| `scripts/ci/ci_policy.py`, `fork_push_reuse.py`, ... | Selection policy and the merge-queue proof lookup. |
| `scripts/ci/upstream_ancestry_guard.py` | `Nous upstream ancestry` job: a queue entry that would squash a Nous sync fails (commit graph only; the hard gate), and main, nightly and dispatch runs alert (never fail) when the latest sync's upstream commit is not an ancestor. Syncs must land as true merges: queue method MERGE. |

## Merge to image: before and after

Before (measured 9 Dec, 20.6 min image):

```mermaid
flowchart LR
  PR[PR CI] --> MQ[merge_group CI 19.5m]
  MQ --> M((main = queue commit))
  M --> PUSH[push CI 17.7m<br/>same SHA, re-runs everything]
  M --> IMG[Fork Agent Image<br/>build+scan 6m, then WAITS for push CI]
  PUSH -. gate: Image required checks pass .-> IMG
  IMG --> HO[Release Handoff<br/>pin PR, waits for Fleet merge ~13m]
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
  IMG --> HO[Release Handoff]
  HO --> FL[Fleet pin PR CI, then Fleet image]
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

Release Handoff starts about 1 s after the image run completes. Its 13 minutes are the pin-PR wait for
the Fleet merge (`open-agent-pin-pr.py`), which is not on the path to the Fleet image, so it is left alone.

## Upstream files still edited in place

| File | Why it stays |
|---|---|
| `workflows/tests.yml` | Fork slice matrix, duration-cache slicing, per-runner worker counts woven through many hunks. A fork copy is the next step (FS-2d). Also carries the nightly cache refresh. |
| `workflows/js-tests.yml` | Fork `ui` shard matrix and 4-core concurrency cap. Same follow-up. |
| `workflows/lint.yml` | Hosted runner, and the ratchet step runs `python scripts/check` with `CI_PR_HEAD_REPOSITORY` so same-repo PRs are told apart. |
| `workflows/repo-guards.yml` | Exposes the critical-findings output the fork review gate reads. |
| `workflows/osv-scanner.yml` | Adds `workflow_call` so `fork-ci.yml` can run it on dependency PRs. |
| `workflows/catalog-tests.yml`, `remote-backends.yml`, `catalog-dead-repos.yml` | One-line hosted-runner swaps; these run on the fork and Blacksmith labels never start there. |
| `actions/detect-changes/action.yml`, `scripts/run-workspace-checks.mjs` | Fork lane outputs and the shard helper `js-tests.yml` calls. |
