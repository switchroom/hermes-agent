---
title: "Github — GitHub via gh CLI: PRs, issues, reviews, repos, auth"
sidebar_label: "Github"
description: "GitHub via gh CLI: PRs, issues, reviews, repos, auth"
---

{/* This page is auto-generated from the skill's SKILL.md by website/scripts/generate-skill-docs.py. Edit the source SKILL.md, not this page. */}

# Github

GitHub via gh CLI: PRs, issues, reviews, repos, auth.

## Skill metadata

| | |
|---|---|
| Source | Bundled (installed by default) |
| Path | `skills/software-development/github` |
| Version | `2.0.0` |
| Author | Ben Barclay (benbarclay), Hermes Agent |
| License | MIT |
| Platforms | linux, macos, windows |
| Tags | `github`, `gh`, `git`, `pull-requests`, `issues`, `code-review`, `repos`, `auth`, `ci` |
| Related skills | [`codebase-inspection`](../../bundled/software-development/software-development-codebase-inspection.md), [`requesting-code-review`](../../bundled/software-development/software-development-requesting-code-review.md) |

## Reference: full SKILL.md

:::info
The following is the complete skill definition that Hermes loads when this skill is triggered. This is what the agent sees as instructions when the skill is active.
:::

# GitHub

Work GitHub end to end with the `gh` CLI (REST fallback where noted): auth,
issues, the PR lifecycle, issue-to-PR delivery, code review, and repo
management. This skill consolidates six former skills; each workflow lives
complete in its reference file — ALWAYS read the matching reference before
starting that workflow, the body below only routes.

## Routing

| Task | Read first |
|---|---|
| Auth broken / new machine / token or SSH setup / gh login | `references/auth.md` |
| Create, triage, label, assign, close issues | `references/issues.md` |
| Branch, commit, open PR, watch CI, merge | `references/pr-workflow.md` |
| Carry an ISSUE to a verified PR (full delivery loop) | `references/issue-to-pr.md` |
| Review someone's PR: diffs, inline comments, verdict | `references/code-review.md` |
| Clone/create/fork repos, remotes, releases | `references/repo-management.md` |

Supporting assets: `scripts/gh-env.sh` + `scripts/git-credential-token.py`
(auth helpers), `templates/` (PR bodies, bug report, feature request),
`references/ci-troubleshooting.md`, `references/conventional-commits.md`,
`references/github-api-cheatsheet.md`, `references/review-output-template.md`.

## Core discipline (applies to every workflow)

- Preflight once per session: `gh auth status` — if it fails, go to
  `references/auth.md` before anything else.
- Prefer `gh` over raw REST; drop to `gh api` only for endpoints the
  porcelain lacks (the cheatsheet lists them).
- Never report CI green without reading exact-head Actions runs/jobs
  yourself (`gh run list --commit <sha>`, `gh run view <id> --json jobs`;
  never `gh pr checks`, `gh run watch` or check-runs); never
  claim merged without verifying `state,mergedAt`.
- CI verdict is fail-closed. Green only when the run list for the exact
  head SHA is non-empty, every run's `headSha` equals that SHA, every run
  is `completed` with `conclusion: success`, and every required job in
  `gh run view <id> --json headSha,status,conclusion,jobs` succeeded. An
  empty list means CI has not started. `queued`, `in_progress`,
  `cancelled`, `timed_out`, `action_required`, `failure` or a SHA
  mismatch are not green. A 403 on an Actions read is a blocker to
  report, with no fallback to check-runs or commit statuses.
- Read full context before writing: `gh issue view --comments` /
  `gh pr view --comments` — decisions live in threads, not titles.
- Sweep for duplicates before creating anything:
  `gh pr list --search` / `gh issue list --search`.

## Verification

- The workflow's own reference file defines done for that task.
- Cross-cutting: every claim about remote state (CI, merge, release,
  issue state) is backed by a fresh `gh` read, never memory.
