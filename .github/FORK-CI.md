# Fork CI and release (switchroom/hermes-agent)

Rule: **fork behaviour lives in fork-only files; Nous's workflow files stay as Nous ships them.** A sync
then never conflicts with fork CI. Nous's workflows name Blacksmith runners as literals, so no variable
or setting can run them here. `fork-ci.yml` does their work on hosted runners by calling Nous's own
scripts and actions. A Nous workflow the fork must not run is disabled by name, never edited.

A file stays only if a release depends on it or it has caught a real fault.

| File | What it protects |
|---|---|
| `.github/workflows/fork-ci.yml` | Tests, JS checks, lints and repository guards. Its required check `All required checks pass` gates every merge and every image. |
| `.github/workflows/fork-linear-lanes.yml` | Required check `Linear plugin lanes pass`: Fleet's real-Agent Linear legs run before the merge. #446 passed without them and blocked three pin PRs. |
| `.github/workflows/fork-agent-image.yml` | Builds, scans, attests and publishes the Agent image, only after Fork CI is green on that exact commit. |
| `.github/workflows/release-handoff.yml` | Opens the Fleet pin PR for the newest image; a 10-minute schedule catches up after an outage. |
| `.github/workflows/fork-nous-sync.yml` | The daily Nous sync. The host starts it at 06:00 Melbourne. |
| `.github/scripts/fork-run-workspace-checks.mjs` | Four-line forwarder that keeps a fork-only desktop test valid; delete the two together. |
| `scripts/ci/fork_nous_sync.py` | The sync's steps: merge, plugin imports, release tags, landing, result. |
| `scripts/ci/fork_rerun_failed_tests.py` | Re-runs a failed slice's files once, alone: one timing race ejected #460 from the queue. |
| `scripts/ci/fork_nous_edit_ratchet.py` | Edited Nous product files must not rise unless the PR body names `NousResearch/hermes-agent#<n>`. |
| `scripts/ci/check_instruction_files.py` | `AGENTS.md` stays the one instruction file; Markdown-only changes skip the test lanes. |
| `scripts/ci/fork_lint_baseline.py` | The type gate ignores errors Nous already carries; without it every sync is red. Also used by `scripts/fork_check`. |
| `scripts/ci/fork_disabled_workflows.txt` | Nous workflows that must stay off here. The sync stops when Nous adds one that is not listed. |
| `scripts/ci/disable_fork_upstream_workflows.py` | Applies that list (needs `gh` admin). |
| `tests/ci/test_fork_workflows.py` | Required check names, the gate's logic, scan-before-publish order, pinned actions, no secrets in PR jobs, Linear scope. |
| `tests/ci/test_fork_nous_sync.py` | The sync never pushes a conflict, never moves a tag, and is red only when someone must act. |
| `tests/ci/test_fork_rerun_failed_tests.py` | A crash, timeout or collection error is never re-run to green. |
| `tests/ci/test_fork_nous_edit_ratchet.py`, `test_check_instruction_files.py`, `test_fork_patches.py` | The rule each guard enforces, on a small repository. |

## How a change reaches the fleet

1. A pull request runs the lanes its files touch. The merge queue runs every lane on the queued commit.
2. The queue fast-forwards `main` to the commit it tested, so the push run finds that green run and
   skips the lanes. Without one (an admin push, an API error) it runs them all.
3. On every push, `fork-agent-image.yml` builds and scans the image, waits for the push run's gate, publishes, attests.
4. `release-handoff.yml` opens the auto-merging Fleet pin PR.

The queue's merge method must be MERGE: a squashed sync drops Nous's history, and the next sync replays
all of it (#412). The `guards` job fails a queue entry that does not contain its pull request's head.

## Review label

`guards` requires `ci-reviewed` when a pull request adds or changes a `.pth` or install-hook file, touches
the MCP catalog, has a critical supply-chain finding, or comes from another repository and edits CI.
A reviewer adds the label and re-runs the failed job. The author never adds it.

## Nous sync

Green means `merged`, `noop` or `dry_run`. Red means someone has to act; the statuses are listed at the
top of `fork_nous_sync.py`, and the host opens a card with the reason. `fork_copies_to_review` in the
result names Nous CI files that `fork-ci.yml` stands in for: a follow-up, never a blocker.

Dry run: `gh workflow run fork-nous-sync.yml -R switchroom/hermes-agent --ref main -f dry_run=true`

## Urgent releases

The fleet rolls new images at most once an hour. A fix that must not wait carries the `release:urgent`
label on its PR here before its image publishes; Fleet copies the label onto the pin PR.
