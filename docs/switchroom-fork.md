# Switchroom and this fork

`AGENTS.md` links here from its `## Switchroom fork` section. `AGENTS.md` is the only instruction file in each directory: `CLAUDE.md` and `AGENT.md` beside it are symlinks to it (guard: `scripts/ci/check_instruction_files.py`, run by `fork-repo-guards.yml`). Edit `AGENTS.md` only. Its text above the Switchroom heading is Nous's and it has a size budget (`scripts/ci/check_agents_md_size.py`), so fork rules live in this page, not in `AGENTS.md`.

`switchroom/hermes-agent` is the Hermes Agent fork that [Switchroom](https://switchroom.ai) builds on. Hermes Agent itself is made by [Nous Research](https://github.com/NousResearch/hermes-agent), and almost everything in this repository is their work. This fork adds a small set of add-ons and packages the result as the agent image the Switchroom distribution uses. Switchroom is not affiliated with or endorsed by Nous Research.

## Fork rules

- **Slimming (smaller diff vs Nous, no behaviour change).** Never edit Nous files, tests or workflows in place. Put our code in new fork-only files, with at most a thin call from the Nous file. Never move a Nous function out of its file. Fork assertions go in new fork-only test files. Keep the code-health ratchet (`scripts/code_health`, Nous's 2,000-line `FILE_LINES` cap) green and never edit its config to pass. Where restoring a Nous file trips it, the trusted Nous parent already excuses it (`--inherited-upstream` in `scripts/code_health/fork_cli.py`, passed by `scripts/fork_check`); never trim code to pass. Where a Nous module that still carries house lines trips a size or complexity cap, or a Nous line arrives with a type error Nous already has, list it in `scripts/code_health/fork_allow.py`. Never add `# health: allow` or `# ty: ignore` to a Nous file, and never extract a helper from a Nous function, to pass a lint. Fork workflows are new files, and unwanted Nous workflows go in `scripts/ci/fork_disabled_workflows.txt` (do not edit them). Nous scripts under `scripts/` are never edited either: where the fork needs different behaviour it runs a fork-only wrapper (`fork_<name>`) that calls the Nous script, and Fork CI calls the wrapper. `scripts/ci/fork_ci_copies.json` lists every copy and wrapper with the Nous file behind it; the daily sync names the ones whose Nous file changed. Keep edits to Nous-owned files such as `README.md` and `AGENTS.md` to a line or two.
- **Tests.** Fork assertions live in new `test_fork_<name>.py` files beside the original test, never in Nous test files and never in a `tests/fork/` directory (the upstream tree-layout test rejects it). Where `/var/tmp` is not writable, `scripts/run_tests.sh` cannot run; start the runner through `python scripts/fork_run_tests_parallel.py --scratch-root /short/disk/path <tests>` instead to select a writable disk-backed temporary parent. The runner creates and sweeps only its `hermes-pytest-<uid>` subtree there, with a fresh `r-*` directory per attempt. Keep the path short, non-hidden and outside `HERMES_HOME` (hidden dirs affect search tests; long paths can exceed Unix socket limits).
- **Plugins over core.** Prefer a plugin or skill to a core edit. Switchroom plugins import `tools`, `agent`, `gateway` and `hermes_cli`. `tests/test_plugin_core_imports.py` in `switchroom/switchroom` resolves those imports against this source on the Agent pin PR. Moving or renaming a module a plugin imports blocks the pin, so keep the old path or leave a shim.
- **Nous sync.** A daily 6am catch-up merges Nous `main` through a PR as a merge commit, never a squash or rebase, so upstream stays an ancestor. A conflict-free sync with full CI green merges and releases with no agent. A conflicting one gets an agent card and a cold review. A sync still needs the `ci-reviewed` label when CI's label policy asks for it (see Workflow edits): 300 or more changed files (CI cannot list them all, so the list counts as unknown; a large catch-up usually hits this), a `.pth` file, an MCP catalog change, or a `.github/` file outside `workflows/` and `actions/`. The sync runs its merged file list through that same policy, never labels its own PR, and names the reasons in its PR body and run summary. Every run also copies the Nous release tags (`vX.Y.Z`) whose commit is in fork main or the sync's cutoff, before the PR opens, since the image's `/api/status` version counts from the highest reachable release tag; it never moves or force-pushes a tag, and holds back a tag whose tree has a tag-triggered workflow the fork has not disabled (a tag push runs the tagged tree's workflows). The committed prompt-surface render (`tests/fixtures/prompt_surface/`) is generated, never merged: a conflict confined to it takes Nous's copy, and the sync then re-renders the snapshot on the merged tree and amends it into the merge commit (if the render cannot run, that sync reports the conflict as before). Resolve for upstream unless an add-on depends on the fork's behaviour, and drop an add-on that upstream now covers. Generic fixes go upstream only with the maintainer's OK. Never open PRs, issues or comments on NousResearch without it.
- **Retiring fixes.** The sync summary and `nous-sync-merge/patch-review.md` identify watched upstream PRs merged into the frozen cutoff. A Retest row names the checks to run against both trees. For conflicts the comparison uses the pre-merge fork. A lookup failure is inconclusive and does not block the sync. Remove only the matching fix after verifying parity, then retire its entry in `scripts/ci/fork_patch_retirement.py`.
- **In-place Nous edits (justified exceptions).** Where a fix cannot sit in a fork-only file, it is a minimal, upstream-offerable edit, listed here with its retest so a Nous sync can drop it once upstream fixes the same lines. `fork_patch_retirement.py` tracks only fixes with an upstream PR; move an entry there when one opens.
  - `docker/stage2-hook.sh`, non-root start as the hermes user. `drop_to_hermes` runs the command directly when not root, so config migration runs again. Non-root starts skip the recursive ownership walk (41 s on a large `installs/`/`cache/uv`) for a one-level check that warns about a mis-owned entry. The dependency refresh and the default-plugin preflight need `HERMES_BOOT_DEPENDENCY_REFRESH=1` / `HERMES_BOOT_DEFAULT_PLUGINS=1` there. Why in place: the hook is one Nous shell script with no seam, and the Nous tests run its blocks by text. Retire when Nous main runs these steps on a non-root start; retest `tests/tools/test_fork_stage2_hook_nonroot_boot.py` on both trees.
- **Review and merge.** One topic per PR, from a fresh worktree. A cold reviewer merges through the merge queue with `--match-head-commit <sha>`. Read CI from Actions runs for the exact head.
- **Names and access.** This fork moved from `mekenthompson/hermes-agent` on 2026-11-18, and GitHub redirects the old URL. Never create a repository at the old name, and never delete or retag images already published under `ghcr.io/mekenthompson/hermes-agent`. The `switchroom` organization rejects fine-grained personal access tokens with a lifetime over 366 days; a 403 from one is that policy.

## The flow

```text
NousResearch/hermes-agent          upstream Hermes Agent, unchanged
        │  regular upstream syncs (merge commits)
        ▼
switchroom/hermes-agent            this fork: upstream + Switchroom add-ons
        │  Fork Agent Image workflow (scan, provenance, SBOM)
        ▼
ghcr.io/switchroom/hermes-agent    the agent image, pinned by digest
        │  Release Handoff opens a pin PR
        ▼
switchroom/switchroom              the Switchroom distribution: a digest-pinned
                                   child image, sidecars, plugins and contracts
```

1. **Upstream.** Nous Research develops Hermes Agent in `NousResearch/hermes-agent`.
2. **This fork.** Upstream code, plus the add-ons below. The fork keeps its own CI on GitHub's standard hosted runners and turns off upstream product workflows it does not ship (desktop installers, the docs site, and similar).
3. **Agent image.** Every image-affecting push to `main` runs `.github/workflows/fork-agent-image.yml`, which builds the complete runtime from the root `Dockerfile`, checks it, scans it for critical vulnerabilities, and publishes `ghcr.io/switchroom/hermes-agent:sha-<commit>` with build-provenance and SBOM attestations. There is no `latest` tag. Consumers pin the digest. Details: [`apps/docs/content/en/developer-guide/fork-agent-image.md`](../apps/docs/content/en/developer-guide/fork-agent-image.md).
4. **Distribution.** `.github/workflows/release-handoff.yml` hands the published digest to [`switchroom/switchroom`](https://github.com/switchroom/switchroom) as an auto-merging pin PR, gated by that repository's own checks. Switchroom then builds its child image on top of that exact digest.

Each release step is a separate change gated by its own repository's checks. Publishing the Agent image starts the normal fleet pin and deployment chain automatically.

## What the add-ons are

The add-ons are the reliability and operations work a long-running, one-container-per-agent deployment needs. They fall into a few groups:

- **Long-running work.** Kanban worker recovery across gateway restarts, respawn and block-loop guards, and clarification routing for background tasks.
- **Messaging delivery.** Gateway fixes for restart drains, redelivery, completion delivery and notification transport, plus Slack and Telegram delivery fixes (thread handling, voice replies, per-topic voice mode).
- **Approvals and safety.** Approval flows that keep a turn's command authority, and smart approval of computer-use actions.
- **Bot Screen and Desktop.** Screen handoff for an agent's own desktop session.
- **Image and release pipeline.** The Fork Agent Image workflow, the Release Handoff, and fork CI tuned to cheap hosted runners.

The canonical list is the history. With a remote named `upstream` pointing at Nous, `git log --no-merges upstream/main..main` shows every commit this fork has on top of upstream.

## CI on this fork (read before pushing)

- **Before push.** Run `python scripts/fork_check`: Nous's `scripts/check` with the two fork rules Fork CI applies (the fork allow-list and the trusted Nous parent in the code-health ratchet, and the type errors Nous already carries). Plain `python scripts/check` is Nous's file, unedited: it is only stricter, so it can fail on Nous-owned lines that Fork CI accepts. A hook installed with `--install-hook` runs the plain one. Then run `scripts/run_tests.sh tests/<area>/`, never bare `pytest`.
- **What CI runs.**
  - `detect` (`scripts/ci/fork_classify_changes.py` on top of Nous's `classify_changes.py`, `ci_policy.py`) picks the lanes from changed paths. For a local preview, set `base` to the PR base SHA and use the committed tree you want to test as `HEAD`. Run `git diff --name-only "$base" HEAD | BASE_SHA="$base" EVENT_NAME=pull_request REPO=switchroom/hermes-agent python3 -m scripts.ci.fork_classify_changes`.
  - Changes to `.github/`, `justfile` or `scripts/hermes-python` trigger broad CI coverage. The repository and event determine which lanes apply.
  - When the Python lane is on, the whole Python suite runs, on pull requests and on `main` alike.
  - The merge queue runs every lane on the queued commit. It skips only the Python tests, and only when that exact tree already passed them in the PR's own run (main has not moved) or an earlier queue run (`scripts/ci/fork_queue_reuse.py`); a queue entry that changes `.github/` never reuses a PR run.
  - A push to `main` reuses the merge-queue run of the same commit (`scripts/ci/fork_push_reuse.py`); otherwise it selects jobs from the pushed diff and runs them in full. A newer push can supersede an in-flight main CI run. Image publication requires the image gate to pass for the exact commit being published. Main push runs also feed the test-duration cache.
- **Fleet integration.** Switchroom’s real-Agent runtime matrix runs in `switchroom/switchroom`, on the Agent pin PR that `release-handoff.yml` opens for each published image. A break there blocks the pin, not this repository's merge.
- **Workflow edits.** A fork (cross-repo) PR that changes `.github/workflows`, `.github/actions` or other CI-review files needs the `ci-reviewed` label. A same-repo PR does not, unless it adds or changes a `.pth` file, touches the MCP catalog, has a critical supply-chain finding, or CI could not list its files; it merges on an APPROVE review plus green CI. External `uses:` must be pinned to a full SHA.
- **Flakes.** A Python test slice re-runs its failing files once, one at a time, after the slice (`scripts/ci/fork_rerun_failed_tests.py`; the runner's in-load retry is off there). The slice passes only if each failing test passes on that re-run; collection errors, crashes, timeouts and more than five failing files are never re-run. A file that passed on its re-run is a flake: a `FLAKY` warning annotation, a row in the job summary and the `test-rerun-report-<slice>` artifact. A flake, or a file that fails twice, is a bug: fix the test with the process_time-ratio pattern.
- **Red `main`.** GitHub's own failed-run notification is the alert. Rerun the failed jobs once; if `main` is still red, fix forward or revert the culprit through a normal PR. Fork Agent Image publishes only behind the exact-SHA image gate, so a red `main` publishes nothing.
- **Release path.** An image-affecting merge starts Fork Agent Image, which publishes behind the exact-SHA image gate. Release Handoff runs one job at a time. Before choosing a base, it waits up to 25 minutes for an earlier pin PR to close, then reads Fleet main and skips superseded revisions. It opens or reuses the Switchroom pin PR, arms auto-merge and waits up to 12 minutes for that PR to merge. If the earlier pin stays open past the first deadline, resolve it and rerun the newest handoff. The Fleet image built from that pin reaches the agents through the hourly auto-roller, so merges batch into one restart.
- **Active workflows.** The upstream workflows listed in `scripts/ci/fork_disabled_workflows.txt` are disabled here. Do not edit them.
- **Branches.** Merges go through the merge queue. If `main` moved and your PR conflicts, merge `origin/main` into your branch and never force-push. Merged branches are deleted automatically.

| CI is red in | Reproduce locally |
|---|---|
| Python lints (ruff, footguns, code health ratchet) | `python scripts/fork_check` (`--only ruff`, `--only footguns,health`) |
| Unmapped contributor email | `python3 scripts/ci/fork_check_contributor_emails.py` (fix: `python3 scripts/fork_audit_pr_attribution.py --fix`) |
| A Python test slice | `scripts/run_tests.sh <failing file>` |

## Attribution corrections

Verified attribution fixes that cannot be added to a landed commit without rewriting history.

- **PR #32, internal plugin execution lifecycle.** Commit `accdd506f608e09e561b8dc5b8437aebfddfe0a7` (an exact cherry-pick of `caf3b46aea3405dacf8ffe5ace850111b27a2cf4`) was produced with OpenAI Codex. The landed commit stays unchanged; this record adds its omitted `Co-authored-by: OpenAI Codex <codex@openai.com>` trailer.

## Where issues go

- **Hermes Agent bugs and features** that reproduce on upstream: [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) and its contribution guide.
- **Switchroom distribution, packaging or this fork's add-ons**: [switchroom/switchroom](https://github.com/switchroom/switchroom). Switchroom is in early access, and [switchroom.ai](https://switchroom.ai) has the current contact route.
- **Security**: never in a public issue. For upstream Hermes, follow [`SECURITY.md`](../SECURITY.md). For Switchroom, follow the [`switchroom/switchroom` security policy](https://github.com/switchroom/switchroom/blob/main/SECURITY.md).
