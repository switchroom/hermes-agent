# GitHub Pull Request Workflow

Complete guide for managing the PR lifecycle. Each section shows the `gh` way first, then the `git` + `curl` fallback for machines without `gh`.

## Prerequisites

- Authenticated with GitHub (see `github-auth` skill)
- Inside a git repository with a GitHub remote

### Quick Auth Detection

```bash
# Determine which method to use throughout this workflow
if command -v gh &>/dev/null && gh auth status &>/dev/null; then
  AUTH="gh"
else
  AUTH="git"
  # Ensure we have a token for API calls
  if [ -z "$GITHUB_TOKEN" ]; then
    if _hermes_env="${HERMES_HOME:-$HOME/.hermes}/.env"; [ -f "$_hermes_env" ] && grep -q "^GITHUB_TOKEN=" "$_hermes_env"; then
      GITHUB_TOKEN=$(grep "^GITHUB_TOKEN=" "$_hermes_env" | head -1 | cut -d= -f2 | tr -d '\n\r')
    elif grep -q "github.com" ~/.git-credentials 2>/dev/null; then
      GITHUB_TOKEN=$(uv run python "${HERMES_HOME:-$HOME/.hermes}/skills/github/github-auth/scripts/git-credential-token.py")
    fi
  fi
fi
echo "Using: $AUTH"
```

### Extracting Owner/Repo from the Git Remote

Many `curl` commands need `owner/repo`. Extract it from the git remote:

```bash
# Works for both HTTPS and SSH remote URLs
REMOTE_URL=$(git remote get-url origin)
OWNER_REPO=$(echo "$REMOTE_URL" | sed -E 's|.*github\.com[:/]||; s|\.git$||')
OWNER=$(echo "$OWNER_REPO" | cut -d/ -f1)
REPO=$(echo "$OWNER_REPO" | cut -d/ -f2)
echo "Owner: $OWNER, Repo: $REPO"
```

---

## 1. Branch Creation

This part is pure `git` — identical either way:

```bash
# Make sure you're up to date
git fetch origin
git checkout main && git pull origin main

# Create and switch to a new branch
git checkout -b feat/add-user-authentication
```

Branch naming conventions:
- `feat/description` — new features
- `fix/description` — bug fixes
- `refactor/description` — code restructuring
- `docs/description` — documentation
- `ci/description` — CI/CD changes

## 2. Making Commits

Use the agent's file tools (`write_file`, `patch`) to make changes, then commit:

```bash
# Stage specific files
git add src/auth.py src/models/user.py tests/test_auth.py

# Commit with a conventional commit message
git commit -m "feat: add JWT-based user authentication

- Add login/register endpoints
- Add User model with password hashing
- Add auth middleware for protected routes
- Add unit tests for auth flow"
```

Commit message format (Conventional Commits):
```
type(scope): short description

Longer explanation if needed. Wrap at 72 characters.
```

Types: `feat`, `fix`, `refactor`, `docs`, `test`, `ci`, `chore`, `perf`

## 3. Pushing and Creating a PR

### Push the Branch (same either way)

```bash
git push -u origin HEAD
```

### Create the PR

**With gh:**

```bash
gh pr create \
  --title "feat: add JWT-based user authentication" \
  --body "## Summary
- Adds login and register API endpoints
- JWT token generation and validation

## Test Plan
- [ ] Unit tests pass

Closes #42"
```

Options: `--draft`, `--reviewer user1,user2`, `--label "enhancement"`, `--base develop`

**With git + curl:**

```bash
BRANCH=$(git branch --show-current)

curl -s -X POST \
  -H "Authorization: token $GITHUB_TOKEN" \
  -H "Accept: application/vnd.github.v3+json" \
  https://api.github.com/repos/$OWNER/$REPO/pulls \
  -d "{
    \"title\": \"feat: add JWT-based user authentication\",
    \"body\": \"## Summary\nAdds login and register API endpoints.\n\nCloses #42\",
    \"head\": \"$BRANCH\",
    \"base\": \"main\"
  }"
```

The response JSON includes the PR `number` — save it for later commands.

To create as a draft, add `"draft": true` to the JSON body.

## 4. Monitoring CI Status

### Check CI Status

For PR acceptance, query the exact PR head's GitHub Actions runs and jobs, not
`gh pr checks`, `statusCheckRollup` or `/commits/<sha>/check-runs`: those read
the Checks API, which a fine-grained personal access token cannot be granted
(HTTP 403 even when CI is green). Verify workflow provenance on the base branch,
latest attempt, pagination completeness, and reread the PR head/base before
accepting. Do not broaden credentials or treat unsupported/mixed app
requirements as satisfied. Use `gh run list`/`gh run view` for interactive
diagnosis, not as acceptance proof; `gh run watch` and `gh run view` without
`--json`/`--log*` also read check-run annotations, so they 403 the same way.

```bash
# The exact head commit of the PR
SHA=$(gh pr view $PR --json headRefOid -q .headRefOid)

# GitHub Actions jobs for every workflow run on that head (latest attempt)
for id in $(gh api "repos/$OWNER/$REPO/actions/runs?head_sha=$SHA&per_page=100" \
              --paginate -q '.workflow_runs[].id'); do
  gh api "repos/$OWNER/$REPO/actions/runs/$id/jobs?filter=latest&per_page=100" \
    --paginate -q '.jobs[] | "  \(.name): \(.status) / \(.conclusion // "pending")"'
done
```

### Poll Until Complete (git + curl)

Bounded poll of the exact head's Actions runs and their latest-attempt jobs,
applying the fail-closed CI verdict in SKILL.md "Core discipline": an empty run
list means CI has not started; any run or job that is not `completed` with
`success`, any `head_sha` mismatch, or a failed (403) Actions read is not
green. It judges the newest run of each workflow. `skipped` jobs are listed,
never counted as evidence: they pass only where the workflow skips them by
design (path filter) and the run's aggregate or required jobs succeeded. Never
fall back to `gh pr checks`, `statusCheckRollup`, `check-runs`, `gh run watch`
or the combined `/commits/<sha>/status`.

```bash
# Check every 30 seconds, up to 10 minutes
SHA=$(git rev-parse HEAD)
API=https://api.github.com/repos/$OWNER/$REPO
AUTH="Authorization: token $GITHUB_TOKEN"
for i in $(seq 1 20); do
  VERDICT=$(curl -sf -H "$AUTH" "$API/actions/runs?head_sha=$SHA&per_page=100" \
    | SHA=$SHA python -c "
import json, os, sys
runs = json.load(sys.stdin)['workflow_runs']
if not runs: sys.exit(print('pending: no runs yet'))
if any(r['head_sha'] != os.environ['SHA'] for r in runs): sys.exit(print('red: head_sha mismatch'))
newest = {}
for r in sorted(runs, key=lambda r: (r['created_at'], r['run_attempt'])):
    newest[r['workflow_id']] = r
runs = list(newest.values())
if any(r['status'] != 'completed' for r in runs): sys.exit(print('pending'))
bad = [r['name'] + '=' + r['conclusion'] for r in runs if r['conclusion'] not in ('success', 'skipped')]
ids = [str(r['id']) for r in runs if r['conclusion'] == 'success']
print('red: ' + ', '.join(bad) if bad else 'runs-ok ' + ' '.join(ids))
" 2>/dev/null) || VERDICT="blocked: Actions runs read failed"
  if [ "${VERDICT%% *}" = "runs-ok" ]; then
    SKIPPED=""
    for id in ${VERDICT#runs-ok}; do
      JOBS=$(curl -sf -H "$AUTH" "$API/actions/runs/$id/jobs?filter=latest&per_page=100" \
        | python -c "
import json, sys
jobs = json.load(sys.stdin)['jobs']
bad = [j['name'] + '=' + str(j['conclusion']) for j in jobs
       if (j['status'], j['conclusion']) not in (('completed', 'success'), ('completed', 'skipped'))]
print('bad no jobs' if not jobs else 'bad ' + ', '.join(bad) if bad else 'skipped ' + ', '.join(j['name'] for j in jobs if j['conclusion'] == 'skipped'))
" 2>/dev/null) || JOBS="bad Actions jobs read failed"
      [ "${JOBS%% *}" = "bad" ] && VERDICT="red: run $id: ${JOBS#bad }" && break
      SKIPPED="$SKIPPED ${JOBS#skipped }"
    done
    [ "${VERDICT%% *}" = "runs-ok" ] && VERDICT="green (skipped by design?:$SKIPPED)"
  fi
  echo "Check $i: $VERDICT"
  case "$VERDICT" in pending*) sleep 30 ;; *) break ;; esac
done
# Anything other than "green" when the loop ends (pending, red, blocked) is not
# green. On "green", confirm every required job is in the success set, not skipped.
```

## 5. Auto-Fixing CI Failures

When CI fails, diagnose and fix. This loop works with either auth method.

### Step 1: Get Failure Details

**With gh:**

```bash
# List recent workflow runs on this branch
gh run list --branch $(git branch --show-current) --limit 5

# View failed logs
gh run view <RUN_ID> --log-failed
```

**With git + curl:**

```bash
BRANCH=$(git branch --show-current)

# List workflow runs on this branch
curl -s \
  -H "Authorization: token $GITHUB_TOKEN" \
  "https://api.github.com/repos/$OWNER/$REPO/actions/runs?branch=$BRANCH&per_page=5" \
  | python -c "
import sys, json
runs = json.load(sys.stdin)['workflow_runs']
for r in runs:
    print(f\"Run {r['id']}: {r['name']} - {r['conclusion'] or r['status']}\")"

# Get failed job logs (download as zip, extract, read)
RUN_ID=<run_id>
curl -s -L \
  -H "Authorization: token $GITHUB_TOKEN" \
  https://api.github.com/repos/$OWNER/$REPO/actions/runs/$RUN_ID/logs \
  -o ~/.hermes/cache/scratch/ci-logs.zip
cd ~/.hermes/cache/scratch && unzip -o ci-logs.zip -d ci-logs
```

Then `read_file` the job logs under `ci-logs/` (`search_files` for `error|FAILED` there finds the failing step).

### Step 2: Fix and Push

After identifying the issue, use file tools (`patch`, `write_file`) to fix it:

```bash
git add <fixed_files>
git commit -m "fix: resolve CI failure in <check_name>"
git push
```

### Step 3: Verify

Re-check CI status using the commands from Section 4 above.

### Auto-Fix Loop Pattern

When asked to auto-fix CI, follow this loop:

1. Check CI status → identify failures
2. Read failure logs → understand the error
3. Use `read_file` + `patch`/`write_file` → fix the code
4. `git add . && git commit -m "fix: ..." && git push`
5. Wait for CI → re-check status
6. Repeat if still failing (up to 3 attempts, then ask the user)

## 6. Merging

**With gh:**

```bash
# Squash merge + delete branch (cleanest for feature branches)
gh pr merge --squash --delete-branch

# Enable auto-merge (merges when all checks pass)
gh pr merge --auto --squash --delete-branch
```

**With git + curl:**

```bash
PR_NUMBER=<number>

# Merge the PR via API (squash)
curl -s -X PUT \
  -H "Authorization: token $GITHUB_TOKEN" \
  https://api.github.com/repos/$OWNER/$REPO/pulls/$PR_NUMBER/merge \
  -d "{
    \"merge_method\": \"squash\",
    \"commit_title\": \"feat: add user authentication (#$PR_NUMBER)\"
  }"

# Delete the remote branch after merge
BRANCH=$(git branch --show-current)
git push origin --delete $BRANCH

# Switch back to main locally
git checkout main && git pull origin main
git branch -d $BRANCH
```

Merge methods: `"merge"` (merge commit), `"squash"`, `"rebase"`

### Enable Auto-Merge (curl)

```bash
# Auto-merge requires the repo to have it enabled in settings.
# This uses the GraphQL API since REST doesn't support auto-merge.
PR_NODE_ID=$(curl -s \
  -H "Authorization: token $GITHUB_TOKEN" \
  https://api.github.com/repos/$OWNER/$REPO/pulls/$PR_NUMBER \
  | python -c "import sys,json; print(json.load(sys.stdin)['node_id'])")

curl -s -X POST \
  -H "Authorization: token $GITHUB_TOKEN" \
  https://api.github.com/graphql \
  -d "{\"query\": \"mutation { enablePullRequestAutoMerge(input: {pullRequestId: \\\"$PR_NODE_ID\\\", mergeMethod: SQUASH}) { clientMutationId } }\"}"
```

## 7. Complete Workflow Example

```bash
# 1. Start from clean main
git checkout main && git pull origin main

# 2. Branch
git checkout -b fix/login-redirect-bug

# 3. (Agent makes code changes with file tools)

# 4. Commit
git add src/auth/login.py tests/test_login.py
git commit -m "fix: correct redirect URL after login

Preserves the ?next= parameter instead of always redirecting to /dashboard."

# 5. Push
git push -u origin HEAD

# 6. Create PR (picks gh or curl based on what's available)
# ... (see Section 3)

# 7. Monitor CI (see Section 4)

# 8. Merge when green (see Section 6)
```

## Useful PR Commands Reference

| Action | gh | git + curl |
|--------|-----|-----------|
| List my PRs | `gh pr list --author @me` | `curl -s -H "Authorization: token $GITHUB_TOKEN" "https://api.github.com/repos/$OWNER/$REPO/pulls?state=open"` |
| View PR diff | `gh pr diff` | `git diff main...HEAD` (local) or `curl -H "Accept: application/vnd.github.diff" ...` |
| Add comment | `gh pr comment N --body "..."` | `curl -X POST .../issues/N/comments -d '{"body":"..."}'` |
| Request review | `gh pr edit N --add-reviewer user` | `curl -X POST .../pulls/N/requested_reviewers -d '{"reviewers":["user"]}'` |
| Close PR | `gh pr close N` | `curl -X PATCH .../pulls/N -d '{"state":"closed"}'` |
| Check out someone's PR | `gh pr checkout N` | `git fetch origin pull/N/head:pr-N && git checkout pr-N` |
