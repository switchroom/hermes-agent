#!/usr/bin/env python3
"""Fork-only helpers for the daily Nous upstream sync (fork-nous-sync.yml).

Each subcommand writes one JSON object to --out, so the workflow and the host
cron can read a single result artifact. Statuses:

  noop            fork already contains upstream main
  conflicts       merge conflicts; nothing pushed; conflict files listed
  new_workflow    merge adds a workflow file that is neither disabled nor known
  plugin_imports_red / plugin_imports_unverified  plugin import resolution failed or
                  could not check a required tree
  ready           clean merge committed locally (try-merge)
  ci_red          the required check failed on the PR head
  ci_timeout      the required check did not finish in time
  queue_busy      the queue is not MERGE and another PR is queued; the flip was not attempted
  needs_host_merge  green, but the token cannot edit the ruleset
  merge_timeout   armed but not merged in time; auto-merge disabled (a flipped ruleset restored)
  error           the merge job failed or produced no usable result
  merged          PR merged as a merge commit (a flipped ruleset restored)
  dry_run         clean merge and checks passed; nothing opened or merged

The fork queue merges with MERGE permanently, so the ruleset flip is a fallback for a
queue someone set back to SQUASH or REBASE.

A ready result lists ``needs_ci_reviewed``: merged files that keep the ``ci-reviewed``
label for every PR, the sync's own included (.pth files and the MCP catalog). The sync
never labels its own PR; when the list is non-empty a maintainer adds the label.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
import traceback
from pathlib import Path

REPO_DEFAULT = "switchroom/hermes-agent"
CHECK_NAME = "All required checks pass"
HERE = Path(__file__).resolve().parent
DISABLED_LIST = HERE / "fork_disabled_workflows.txt"
COPIES_LIST = HERE / "fork_ci_copies.json"
WORKFLOW_DIR = ".github/workflows"


def run(args, cwd=None, check=True, timeout=900):
    return subprocess.run(
        args, cwd=cwd, check=check, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=timeout)


def git(cwd, *args, check=True):
    return run(["git", *args], cwd=cwd, check=check).stdout.strip()


def write_result(out, **fields):
    Path(out).write_text(json.dumps(fields, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps(fields, sort_keys=True))


def disabled_names(path=DISABLED_LIST):
    names = set()
    for line in Path(path).read_text(encoding="utf-8-sig").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            names.add(line)
    return names


def workflow_files(cwd, rev):
    out = git(cwd, "ls-tree", "--name-only", rev, WORKFLOW_DIR + "/")
    return {Path(p).name for p in out.splitlines() if p.endswith((".yml", ".yaml"))}


def new_enabled_workflows(base_files, merged_files, disabled):
    """Workflow files the merge adds that would run on the fork."""
    return sorted(merged_files - base_files - disabled)


def fork_copies(path=COPIES_LIST):
    """{upstream file: the fork-only files that stand in for it}: a copy the fork runs instead
    of it (CI files, tests), or a wrapper that runs it with the fork's rules (scripts)."""
    groups = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    merged = {}
    for group in ("copies", "test_copies", "wrappers"):
        for upstream, forks in groups.get(group, {}).items():
            merged.setdefault(upstream, []).extend([forks] if isinstance(forks, str) else forks)
    return merged


def fork_copies_to_review(cwd, base, head, copies):
    """Fork copies and wrappers whose upstream file this merge changed. Alert only: the upstream
    file merges clean because the fork never edits it, so its change reaches a copy only when
    ported, and a wrapper may lean on a name the change moved."""
    changed = set(git(cwd, "diff", "--name-only", base, head, "--", *copies).splitlines())
    return sorted({fork for upstream, forks in copies.items() if upstream in changed for fork in forks})


def try_merge(cwd, cutoff, out, message):
    base = git(cwd, "rev-parse", "HEAD")
    cutoff = git(cwd, "rev-parse", "--verify", cutoff + "^{commit}")
    meta = {"base": base, "cutoff": cutoff}
    if run(["git", "merge-base", "--is-ancestor", cutoff, base], cwd=cwd, check=False).returncode == 0:
        return write_result(out, status="noop", commits=0, **meta)
    commits = int(git(cwd, "rev-list", "--count", f"{base}..{cutoff}"))
    meta["commits"] = commits
    merged = run(["git", "-c", "user.name=Ken Thompson", "-c", "user.email=me@kenthompson.com.au",
                  "merge", "--no-edit", "-m", message, cutoff], cwd=cwd, check=False)
    if merged.returncode != 0:
        files = git(cwd, "diff", "--name-only", "--diff-filter=U", check=False).splitlines()
        run(["git", "merge", "--abort"], cwd=cwd, check=False)
        # A failed merge with no conflict files is an error, not a clean sync.
        status = "conflicts" if files else "error"
        return write_result(out, status=status, conflict_files=files,
                            detail=(merged.stderr or merged.stdout)[-400:], **meta)
    head = git(cwd, "rev-parse", "HEAD")
    meta["fork_copies_to_review"] = fork_copies_to_review(cwd, base, head, fork_copies())
    meta["needs_ci_reviewed"] = label_required_files(
        git(cwd, "diff", "--name-only", base, head).splitlines())
    added = new_enabled_workflows(workflow_files(cwd, base), workflow_files(cwd, head), disabled_names())
    if added:
        return write_result(out, status="new_workflow", new_workflows=added, head=head, **meta)
    return write_result(out, status="ready", head=head, **meta)


def label_required_files(files):
    """Files that keep the ``ci-reviewed`` label even on a same-repo PR (ci_policy.selected_jobs).

    The label is a deliberate human gate for these, so the sync reports them instead of
    labelling its own PR. The rules come from fork_review_files so they cannot drift.
    """
    import runpy

    is_mcp_catalog = runpy.run_path(str(HERE / "fork_review_files.py"))["is_mcp_catalog"]
    return sorted({f for f in files if f.endswith(".pth") or is_mcp_catalog(f)})


def plugin_imports(core, switchroom, private, out, require_private=False):
    """Run switchroom's plugin-import resolution against the merged Core tree.

    Reuses tests/test_plugin_core_imports.py from the switchroom checkout, so the
    resolution rules stay in one place. Private plugins are checked when present.
    """
    import importlib.util
    import os
    import unittest

    os.environ["HERMES_AGENT_SRC"] = str(Path(core).resolve())
    path = Path(switchroom) / "tests" / "test_plugin_core_imports.py"
    spec = importlib.util.spec_from_file_location("switchroom_plugin_core_imports", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    case = mod.PluginCoreImportTests("test_public_plugin_core_imports_resolve")
    checked = {}
    problems = []
    trees = [("switchroom", Path(switchroom) / "plugins")]
    if private and (Path(private) / "image" / "plugins").is_dir():
        trees.append(("private", Path(private) / "image" / "plugins"))
    for label, tree in trees:
        try:
            checked[label] = case.check_tree(tree, label + ":")
        except AssertionError as exc:
            problems.append(str(exc)[:1500])
    skipped = [] if "private" in checked else ["private"]
    if problems:
        status = "plugin_imports_red"
    elif skipped and require_private:
        status = "plugin_imports_unverified"
    else:
        status = "plugin_imports_ok"
    write_result(out, status=status, checked=checked, skipped=skipped, problems=problems)
    return 0 if status == "plugin_imports_ok" else 1


def pr_body(result, run_url, repo_url="https://github.com/NousResearch/hermes-agent"):
    return (
        f"Nous upstream sync (automated): merge NousResearch/hermes-agent "
        f"`{result['cutoff'][:12]}` ({result['commits']} commits) into fork main "
        f"`{result['base'][:12]}`. Merge commit, Nous stays an ancestor.\n\n"
        f"Cutoff SHA frozen at run start: `{result['cutoff']}`.\n"
        "Clean merge, no conflicts. Lands through the merge queue as a merge commit "
        "(the queue merges with MERGE).\n\n"
        f"Run: {run_url}\n\nAuthor: Ken Thompson.\n"
    ) + _label_note(result.get("needs_ci_reviewed") or []) + _copies_note(
        result.get("fork_copies_to_review") or [])


def _label_note(files):
    if not files:
        return ""
    return ("\n**Needs the `ci-reviewed` label** before CI can pass (.pth or MCP catalog changes "
            "keep it for every PR): " + ", ".join(f"`{f}`" for f in files) + ". After labelling, "
            "arm auto-merge with the MERGE method.\n")


def _copies_note(copies):
    if not copies:
        return ""
    return ("\nFollow-up, not a blocker: Nous changed files the fork runs its own copy or wrapper of. "
            "Port what applies to: " + ", ".join(f"`{c}`" for c in copies) + ".\n")


def gh_json(args, check=True):
    res = run(["gh", *args], check=check)
    return json.loads(res.stdout) if res.stdout.strip() else None


def check_state(repo, sha):
    """'success', 'red', or None while the required check has not finished."""
    data = gh_json(["api", f"repos/{repo}/commits/{sha}/check-runs?per_page=100"])
    runs = [r for r in data["check_runs"] if r["name"] == CHECK_NAME]
    if not runs:
        return None
    latest = max(runs, key=lambda r: r["id"])
    if latest["status"] != "completed":
        return None
    return "success" if latest["conclusion"] == "success" else "red"


def wait_ci(repo, sha, timeout_s, interval_s=60, sleep=time.sleep, now=time.monotonic):
    deadline = now() + timeout_s
    while now() < deadline:
        state = check_state(repo, sha)
        if state:
            return state
        sleep(interval_s)
    return "timeout"


def ruleset_with_method(rs, method):
    body = {k: rs[k] for k in ("name", "target", "enforcement", "conditions", "bypass_actors", "rules")}
    body = json.loads(json.dumps(body))
    for rule in body["rules"]:
        if rule["type"] == "merge_queue":
            rule["parameters"]["merge_method"] = method
    return body


def queue_method(rs):
    for rule in rs["rules"]:
        if rule["type"] == "merge_queue":
            return rule["parameters"]["merge_method"]
    raise SystemExit("ruleset has no merge_queue rule")


def put_ruleset(repo, rs_id, body):
    subprocess.run(["gh", "api", "-X", "PUT", f"repos/{repo}/rulesets/{rs_id}", "--input", "-"],
                   input=json.dumps(body), check=True, capture_output=True, text=True,
                   encoding="utf-8", errors="replace", timeout=120)


def find_queue_ruleset(repo):
    for item in gh_json(["api", f"repos/{repo}/rulesets"]):
        rs = gh_json(["api", f"repos/{repo}/rulesets/{item['id']}"])
        if any(r["type"] == "merge_queue" for r in rs["rules"]):
            return rs
    raise SystemExit("no ruleset with a merge_queue rule")


QUEUE_QUERY = (
    "query($o:String!,$r:String!){repository(owner:$o,name:$r){mergeQueue(branch:\"main\")"
    "{entries(first:100){nodes{pullRequest{number}}}}}}"
)


def queued_prs(repo):
    """PR numbers sitting in the merge queue, including ones enqueued directly."""
    owner, name = repo.split("/", 1)
    data = gh_json(["api", "graphql", "-f", f"query={QUEUE_QUERY}", "-F", f"o={owner}",
                    "-F", f"r={name}"])
    queue = ((data or {}).get("data") or {}).get("repository", {}).get("mergeQueue") or {}
    nodes = (queue.get("entries") or {}).get("nodes") or []
    return [n["pullRequest"]["number"] for n in nodes if n.get("pullRequest")]


def other_armed_prs(repo, own):
    """Other PRs with auto-merge armed or already queued (autoMergeRequest is null once queued)."""
    prs = gh_json(["pr", "list", "-R", repo, "--state", "open", "--json", "number,autoMergeRequest",
                   "--limit", "100"])
    busy = {p["number"] for p in prs if p["autoMergeRequest"]}
    busy.update(queued_prs(repo))
    busy.discard(own)
    return sorted(busy)


def arm(repo, pr, head, out, merge_timeout_s, busy_timeout_s, sleep=time.sleep):
    """Arm auto-merge (MERGE) on the exact head and wait; flip the queue first only if needed.

    Other armed or queued PRs only matter when the queue must be flipped: a flip would
    land them as merge commits too. A queue that already merges with MERGE takes the
    sync alongside them, so the idle wait (and its queue_busy result) is skipped.
    """
    rs = find_queue_ruleset(repo)
    if queue_method(rs) != "MERGE":
        deadline = time.monotonic() + busy_timeout_s
        while other_armed_prs(repo, pr):
            if time.monotonic() > deadline:
                return write_result(out, status="queue_busy", pr=pr, head=head)
            sleep(60)
        # Read again after the wait: the method may have changed meanwhile.
        rs = find_queue_ruleset(repo)
    original = queue_method(rs)
    flipped = False
    status = "merge_timeout"
    extra = {}
    try:
        if original != "MERGE":
            # Re-check right before the flip: a PR may have been queued while we waited.
            if other_armed_prs(repo, pr):
                return write_result(out, status="queue_busy", pr=pr, head=head)
            try:
                put_ruleset(repo, rs["id"], ruleset_with_method(rs, "MERGE"))
            except subprocess.CalledProcessError as exc:
                return write_result(out, status="needs_host_merge", pr=pr, head=head,
                                    detail=(exc.stderr or "")[-300:])
            flipped = True
        run(["gh", "pr", "merge", str(pr), "-R", repo, "--auto", "--merge",
             "--match-head-commit", head])
        end = time.monotonic() + merge_timeout_s
        while time.monotonic() < end:
            view = gh_json(["pr", "view", str(pr), "-R", repo, "--json", "state,mergeCommit"])
            if view["state"] == "MERGED":
                status = "merged"
                break
            if view["state"] == "CLOSED":
                status = "merge_timeout"
                break
            sleep(60)
        if status != "merged":
            run(["gh", "pr", "merge", str(pr), "-R", repo, "--disable-auto"], check=False)
    except Exception as exc:  # health: allow BLE001 -- arm boundary: report any failure, then restore the ruleset in finally
        traceback.print_exc()
        status = "error"
        extra["detail"] = str(exc)[-300:]
    finally:
        if flipped:
            try:
                put_ruleset(repo, rs["id"], ruleset_with_method(rs, original))
                now = queue_method(find_queue_ruleset(repo))
                if now != original:
                    print(f"ruleset NOT restored: {now}", file=sys.stderr)
                    status = "ruleset_restore_failed"
            except Exception as exc:  # health: allow BLE001 -- a failed restore must be reported, never lose the result artifact
                traceback.print_exc()
                print(f"ruleset restore raised: {exc}", file=sys.stderr)
                status = "ruleset_restore_failed"
                extra["restore_error"] = str(exc)[-300:]
    write_result(out, status=status, pr=pr, head=head, ruleset_restored=flipped,
                 original_method=original, **extra)


def load_artifact_json(art, name, required):
    """Read one JSON artifact file. A required file that is missing is an error, never {}."""
    path = Path(art) / name
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8-sig"))
    if required:
        raise FileNotFoundError(f"required artifact file {name} not found under {art}")
    return {}


def build_result(art, merge_job, plugins_job, publish_job, run_url):
    """Fold the job artifacts into the result.json the host cron reads.

    The merge artifact is required whenever the merge job succeeded: a missing file means the
    download layout is wrong, and the report must fail loudly instead of writing status=error.
    """
    merge = load_artifact_json(art, "merge.json", required=merge_job == "success")
    plugins = load_artifact_json(art, "plugins.json", required=False)
    publish = load_artifact_json(art, "publish.json", required=False)
    status = merge.get("status") or "error"
    if status == "ready":
        if plugins_job != "success":
            status = plugins.get("status") or "plugin_imports_red"
        else:
            status = publish.get("status") or "error"
    return {"status": status, "run_url": run_url,
            "cutoff": merge.get("cutoff"), "commits": merge.get("commits"),
            "conflict_files": merge.get("conflict_files", []),
            "new_workflows": merge.get("new_workflows", []),
            "fork_copies_to_review": merge.get("fork_copies_to_review", []),
            "needs_ci_reviewed": merge.get("needs_ci_reviewed", []),
            "pr": publish.get("pr"), "plugins": plugins}


def result_summary(result):
    """Markdown for the run summary: the status, the label note when one applies, the JSON."""
    head = "### Nous sync: " + result["status"] + "\n\n"
    labels = result.get("needs_ci_reviewed") or []
    if labels and result["status"] not in ("noop", "merged"):
        pr = f"PR #{result['pr']}" if result.get("pr") else "the sync PR"
        head += (f"**{pr} needs the `ci-reviewed` label** (.pth or MCP catalog changes keep it for "
                 "every PR); a red or pending review-label gate is expected until a maintainer adds "
                 "it, then arms auto-merge with MERGE. Files: "
                 + ", ".join(f"`{f}`" for f in labels) + "\n\n")
    return head + "```json\n" + json.dumps(result, indent=2) + "\n```\n"


def _cmd_build_result(args):
    result = build_result(args.art, args.merge_job, args.plugins_job, args.publish_job, args.run_url)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "result.json").write_text(json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    Path(args.summary).write_text(result_summary(result), encoding="utf-8")
    print(json.dumps(result, sort_keys=True))
    return 0 if result["status"] in ("noop", "dry_run", "merged") else 1


def main(argv=None):
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("try-merge")
    m.add_argument("--cutoff", required=True)
    m.add_argument("--out", required=True)
    m.add_argument("--message", default="Align with Nous main (Nous upstream sync, automated)")
    m.add_argument("--cwd", default=".")
    b = sub.add_parser("pr-body")
    b.add_argument("--result", required=True)
    b.add_argument("--run-url", required=True)
    w = sub.add_parser("wait-ci")
    w.add_argument("--repo", default=REPO_DEFAULT)
    w.add_argument("--sha", required=True)
    w.add_argument("--out", required=True)
    w.add_argument("--timeout-min", type=int, default=75)
    pi = sub.add_parser("plugin-imports")
    pi.add_argument("--core", required=True)
    pi.add_argument("--switchroom", required=True)
    pi.add_argument("--private", default="")
    pi.add_argument("--out", required=True)
    pi.add_argument("--require-private", action="store_true")
    a = sub.add_parser("arm")
    a.add_argument("--repo", default=REPO_DEFAULT)
    a.add_argument("--pr", type=int, required=True)
    a.add_argument("--head", required=True)
    a.add_argument("--out", required=True)
    a.add_argument("--merge-timeout-min", type=int, default=90)
    a.add_argument("--busy-timeout-min", type=int, default=30)
    r = sub.add_parser("build-result")
    r.add_argument("--art", required=True)
    r.add_argument("--merge-job", required=True)
    r.add_argument("--plugins-job", required=True)
    r.add_argument("--publish-job", required=True)
    r.add_argument("--run-url", required=True)
    r.add_argument("--out", required=True)
    r.add_argument("--summary", required=True)
    args = p.parse_args(argv)
    return _COMMANDS[args.cmd](args)


def _cmd_try_merge(args):
    try_merge(args.cwd, args.cutoff, args.out, args.message)
    return 0


def _cmd_pr_body(args):
    res = json.loads(Path(args.result).read_text(encoding="utf-8-sig"))
    print(pr_body(res, args.run_url))
    return 0


def _cmd_wait_ci(args):
    state = wait_ci(args.repo, args.sha, args.timeout_min * 60)
    status = {"success": "green", "red": "ci_red", "timeout": "ci_timeout"}[state]
    write_result(args.out, status=status, head=args.sha)
    return 0 if state == "success" else 1


def _cmd_plugin_imports(args):
    return plugin_imports(args.core, args.switchroom, args.private, args.out,
                          args.require_private)


def _cmd_arm(args):
    arm(args.repo, args.pr, args.head, args.out, args.merge_timeout_min * 60,
        args.busy_timeout_min * 60)
    return 0


_COMMANDS = {
    "try-merge": _cmd_try_merge,
    "pr-body": _cmd_pr_body,
    "wait-ci": _cmd_wait_ci,
    "plugin-imports": _cmd_plugin_imports,
    "arm": _cmd_arm,
    "build-result": _cmd_build_result,
}


if __name__ == "__main__":
    raise SystemExit(main())
