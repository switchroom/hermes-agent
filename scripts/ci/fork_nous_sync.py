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
  ruleset_restore_failed  a flipped queue could not be set back; fix it by hand
  error           the merge job failed or produced no usable result
  merged          PR merged as a merge commit (a flipped ruleset restored)
  dry_run         clean merge and checks passed; nothing opened or merged

The fork queue merges with MERGE permanently, so the ruleset flip is a fallback for a
queue someone set back to SQUASH or REBASE.

Queueing is three steps so no GitHub App token (one hour) outlives its use: ``arm``
(fresh App token: flip if needed, arm auto-merge, write armed.json), ``wait-merge`` (the
job's own token, which lasts the whole job) and ``finalize`` (another fresh App token:
disable auto-merge unless merged, restore a flipped queue, write arm.json).

``copy-tags`` copies Nous release tags (``v<major>.<minor>.<patch>``) to the fork, because the
image's version stamp (scripts/releases/distance.py, read by /api/status) counts from the highest
release tag reachable from the built commit, and the merge brings commits, never tags. A tag is
copied only when the fork lacks that name and its commit is in fork main's history or the
cutoff's (what the sync PR brings in). The tag object is pushed as Nous made it, never forced:
an existing fork tag is never moved, one that differs from Nous is only reported. It runs before
the sync PR opens, so the queue build of the sync commit already sees the tags.

A tag push runs the workflows of the tagged commit's own tree (the Nous tree), and the App token
that pushes does start workflows. So before the push every planned tag's tree is read: a workflow
there that a tag push or tag creation would start holds the tag back (``unsafe``) unless the fork
has that workflow disabled. A workflow the fork has not registered cannot be disabled, so it
holds the tag too, and so does any read, parse or API error, and any entry in the workflow
directory that is not a regular .yml/.yaml file (Markdown aside).

``tests/fixtures/prompt_surface/`` is generated output (``scripts/ci/prompt_surface.py render``), so
the sync never merges it by hand. ``try-merge`` resolves a conflict confined to that directory with
Nous's copy (``surface_taken_from_nous``), and ``regenerate-surface`` then re-renders the snapshot on
the merged tree and amends it into the merge commit. A conflict anywhere else still stops the sync;
the snapshot is then listed apart (``surface_regenerates``), not among ``conflict_files``: whoever
resolves the rest takes Nous's copy and re-renders it (``prompt_surface.py render``).
If the render cannot run, a merge that took Nous's copy reports ``conflicts`` (the snapshot would be
stale) and a clean merge stays ``ready`` (its PR CI runs tests/ci/test_prompt_surface.py).

A ready result lists ``needs_ci_reviewed``: why CI will require the ``ci-reviewed`` label
on the sync PR, worked out by running the merged file list through the CI policy itself
(fork_classify_changes + ci_policy.selected_jobs). Usual reasons: 300 or more changed
files (CI treats the list as unknown), a .pth file, the MCP catalog, or a .github/ file
outside workflows/ and actions/. The label is a deliberate human gate, so the sync never
labels its own PR; it names the reasons in the PR body and the run summary.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
import traceback
from pathlib import Path
from urllib.parse import quote

REPO_DEFAULT = "switchroom/hermes-agent"
CHECK_NAME = "All required checks pass"
HERE = Path(__file__).resolve().parent
DISABLED_LIST = HERE / "fork_disabled_workflows.txt"
COPIES_LIST = HERE / "fork_ci_copies.json"
WORKFLOW_DIR = ".github/workflows"


GENERATED_SURFACE = "tests/fixtures/prompt_surface/"
COMPARE_FILE_CAP = 300  # mirrors classify_changes.COMPARE_FILE_CAP, for the reason text only
# One gh call must never eat a step's budget: the step timeouts in fork-nous-sync.yml assume it.
GH_TIMEOUT_S = 120


def run(args, cwd=None, check=True, timeout=900):
    return subprocess.run(
        args, cwd=cwd, check=check, capture_output=True, text=True, encoding="utf-8",
        errors="replace", timeout=timeout)


def gh(args, check=True):
    return run(["gh", *args], check=check, timeout=GH_TIMEOUT_S)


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
    merged = run(["git", "-c", "user.name=github-actions[bot]", "-c",
                  "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                  "merge", "--no-edit", "-m", message, cutoff], cwd=cwd, check=False)
    if merged.returncode != 0:
        files = git(cwd, "diff", "--name-only", "--diff-filter=U", check=False).splitlines()
        if files and _take_nous_surface(cwd, files):
            meta["surface_taken_from_nous"] = files
            return _merged_result(cwd, base, out, meta)
        run(["git", "merge", "--abort"], cwd=cwd, check=False)
        # A failed merge with no conflict files is an error, not a clean sync.
        status = "conflicts" if files else "error"
        # Beside a real conflict the generated snapshot is not one to resolve by hand: it is listed
        # apart, to take from Nous and re-render once the rest is resolved.
        real = [f for f in files if not f.startswith(GENERATED_SURFACE)]
        surface = [f for f in files if f.startswith(GENERATED_SURFACE)] if real else []
        return write_result(out, status=status, conflict_files=real or files, surface_regenerates=surface,
                            detail=(merged.stderr or merged.stdout)[-400:], **meta)
    return _merged_result(cwd, base, out, meta)


def _take_nous_surface(cwd, files):
    """Resolve a conflict confined to the generated snapshot with Nous's copy and commit the merge."""
    if not all(f.startswith(GENERATED_SURFACE) for f in files):
        return False
    for name in files:
        # Nous deleted it: drop it (the render below recreates whatever the merged tree produces).
        if run(["git", "checkout", "--theirs", "--", name], cwd=cwd, check=False).returncode != 0:
            if run(["git", "rm", "-q", "--", name], cwd=cwd, check=False).returncode != 0:
                return False
    run(["git", "add", "-A", "--", GENERATED_SURFACE], cwd=cwd, check=False)
    # --cleanup=strip drops the "# Conflicts:" lines git writes into MERGE_MSG.
    return run(["git", "-c", "user.name=github-actions[bot]", "-c",
                "user.email=41898282+github-actions[bot]@users.noreply.github.com",
                "commit", "--no-edit", "--cleanup=strip", "-q"], cwd=cwd, check=False).returncode == 0


def regenerate_surface(cwd, result, python):
    """Re-render the prompt-surface snapshot on the merged tree; amend it into the merge commit."""
    res = json.loads(Path(result).read_text(encoding="utf-8-sig"))
    if res.get("status") != "ready":
        return res
    taken = res.get("surface_taken_from_nous", [])
    try:
        head = _render_and_amend(cwd, res["head"], python) if python else None
    except (subprocess.SubprocessError, OSError, RuntimeError) as exc:
        print(f"prompt-surface render failed: {exc}", file=sys.stderr)
        head = None
    if head is None:
        res["surface_regenerated"] = False
        if taken:
            # Conflicts compare against the pre-merge fork, so the merge commit is not a head.
            res.pop("head", None)
            res.update(status="conflicts", conflict_files=taken,
                       detail="the prompt-surface snapshot conflicted and could not be re-rendered")
    else:
        if head != res["head"]:
            res["head"] = head
            res["needs_ci_reviewed"] = label_required_files(cwd, res["base"], head)
        res["surface_regenerated"] = True
    write_result(result, **res)
    return res


def _render_and_amend(cwd, merge, python):
    """The merge commit with a fresh render amended in, or None when the render fails."""
    # Inside the step's 12 minutes, so a hung render still falls back here (its child stops at 600 s).
    if run([python, "scripts/ci/prompt_surface.py", "render"], cwd=cwd, check=False, timeout=660).returncode != 0:
        return None
    if not git(cwd, "status", "--porcelain", "--", GENERATED_SURFACE):
        return merge
    git(cwd, "add", "-A", "--", GENERATED_SURFACE)
    git(cwd, "-c", "user.name=github-actions[bot]", "-c",
        "user.email=41898282+github-actions[bot]@users.noreply.github.com",
        "commit", "-q", "--amend", "--no-edit", "--", GENERATED_SURFACE)
    head = git(cwd, "rev-parse", "HEAD")
    stray = [f for f in git(cwd, "diff", "--name-only", merge, head).splitlines()
             if not f.startswith(GENERATED_SURFACE)]
    if stray:
        git(cwd, "reset", "-q", "--soft", merge)  # HEAD back to the published merge commit
        raise RuntimeError(f"the amend touched files outside the snapshot: {stray}")
    return head


def _merged_result(cwd, base, out, meta):
    head = git(cwd, "rev-parse", "HEAD")
    meta["fork_copies_to_review"] = fork_copies_to_review(cwd, base, head, fork_copies())
    meta["needs_ci_reviewed"] = label_required_files(cwd, base, head)
    added = new_enabled_workflows(workflow_files(cwd, base), workflow_files(cwd, head), disabled_names())
    if added:
        return write_result(out, status="new_workflow", new_workflows=added, head=head, **meta)
    return write_result(out, status="ready", head=head, **meta)


def _ci_policy_modules():
    """The CI classifier and policy from this script's own checkout, never the merged tree."""
    import importlib

    root = str(HERE.parents[1])
    if root not in sys.path:
        sys.path.insert(0, root)
    names = ("fork_classify_changes", "ci_policy", "fork_review_files", "pr_changed_files")
    return [importlib.import_module(f"scripts.ci.{name}") for name in names]


def label_required_files(cwd, base, head):
    """Why CI will require ``ci-reviewed`` on the sync's own PR; ``[]`` when it will not.

    Asks the real policy instead of copying its rules: the merge's file list goes through the
    same steps as the PR's detect job (local diff, the 300-file cap, fork_classify_changes) and
    then ci_policy.selected_jobs for a same-repo pull_request. The label is a deliberate human
    gate, so the sync reports the reasons instead of labelling itself.
    """
    try:
        classifier, policy, review, pr_files = _ci_policy_modules()
        lines = pr_files._local_diff(base, head, Path(cwd))
        if lines is None:
            raise RuntimeError("git could not list the merge's files")
        files = classifier.changed_paths(lines)
        lanes = classifier.classify(files, fork=True, root=Path(cwd))
        reviewed = review.ci_review_files(files)
        flags = {lane: str(on).lower() for lane, on in lanes.items()}
        flags["ci_review_files"] = json.dumps(reviewed)
        needed = policy.selected_jobs(flags, policy.FORK, "pull_request",
                                      head_repository=policy.FORK)["review-labels"]
    except Exception as exc:  # health: allow BLE001 -- a report helper: say the label may be needed, never fail the sync
        return [f"unknown: the CI label policy could not run here ({str(exc)[:200]}), "
                "so check the review-labels job"]
    if not needed:
        return []
    return _label_reasons(len(lines), files, reviewed, review, classifier) or [
        "the CI label policy requires it (reason not identified: see the review-labels job)"]


def _label_reasons(count, files, reviewed, review, classifier):
    if not files:
        return [f"{count} changed files: at or over the {COMPARE_FILE_CAP}-file cap, "
                "so CI treats the list as unknown"]
    reasons = [f"`{f}` (.pth file)" for f in files if f.endswith(".pth")]
    reasons += [f"`{f}` (MCP catalog)" for f in files if review.is_mcp_catalog(f)]
    if not reviewed:
        # The ci_review lane is on with no reviewable file to name: CI config the label files
        # list does not cover, which ci_policy treats as an unknown list.
        reasons += [f"`{f}` (CI config outside .github/workflows and .github/actions)"
                    for f in files
                    if f.startswith(".github/") or f in classifier._CI_CONFIG_FILES]
    return reasons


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


# Final releases only. Canary, channel and rc tags carry a suffix or build metadata, name no
# release and stay upstream.
RELEASE_TAG_RE = re.compile(r"^v\d+\.\d+\.\d+$")
# Upstream tags are fetched here, never into refs/tags, so the clone's own tags stay the fork's.
NOUS_TAG_NS = "refs/nous-tags/"


def remote_release_tags(cwd, remote):
    """{name: (tag object, peeled commit)} for a remote's release tags. Lists refs, fetches nothing."""
    direct, peeled = {}, {}
    for line in git(cwd, "ls-remote", "--tags", remote, "refs/tags/v*").splitlines():
        sha, _, ref = line.partition("\t")
        name = ref.removeprefix("refs/tags/")
        if name.endswith("^{}"):
            peeled[name[:-3]] = sha
        else:
            direct[name] = sha
    return {name: (sha, peeled.get(name, sha)) for name, sha in direct.items()
            if RELEASE_TAG_RE.match(name)}


def _reachable(cwd, commit, roots):
    return any(run(["git", "merge-base", "--is-ancestor", commit, root], cwd=cwd,
                   check=False).returncode == 0 for root in roots)


def plan_tags(cwd, upstream_tags, fork_tags, roots):
    """Which Nous release tags to copy. A name the fork has is never copied (``differs`` when
    its commit is not Nous's); a commit outside every root waits for a later sync (``pending``)."""
    copy, pending, differs = [], [], []
    for name in sorted(upstream_tags):
        _obj, commit = upstream_tags[name]
        if name in fork_tags:
            if fork_tags[name][1] != commit:
                differs.append(name)
        elif _reachable(cwd, commit, roots):
            copy.append(name)
        else:
            pending.append(name)
    return copy, pending, differs


def fires_on_tags(on):
    """Whether a workflow's ``on:`` starts it on a tag push or tag creation: push with tags or
    tags-ignore, a push with no branch filter (that also fires on tags) or ``create``."""
    if isinstance(on, str):
        on = [on]
    if isinstance(on, list):
        on = dict.fromkeys(on)
    if not isinstance(on, dict):
        raise ValueError(f"unreadable on: {on!r}")
    if "create" in on:
        return True
    if "push" not in on:
        return False
    push = on["push"]
    if not isinstance(push, dict):
        return True
    # A bare ``branches:`` key (null) filters nothing. A tags key fires whatever its value.
    branch_filters = {key for key in ("branches", "branches-ignore") if push.get(key) is not None}
    return "tags" in push or "tags-ignore" in push or not branch_filters


_REGULAR_FILE_MODES = ("100644", "100755")


def _workflow_entries(cwd, commit):
    """``[(mode, type, object, name)]`` for ``commit``'s workflow directory, ``[]`` when the tree
    has none. Raises when the commit or its tree is missing: never read as "no workflows"."""
    git(cwd, "cat-file", "-e", f"{commit}^{{tree}}")
    tree = f"{commit}:{WORKFLOW_DIR}"
    kind = run(["git", "cat-file", "-t", tree], cwd=cwd, check=False)
    if kind.returncode != 0:
        return []
    if kind.stdout.strip() != "tree":
        raise ValueError(f"{WORKFLOW_DIR} is a {kind.stdout.strip()}, not a directory")
    # -z: names come raw, never C-quoted (a quoted "caf\303\251.yml" would not end in .yml).
    listing = run(["git", "ls-tree", "-z", tree], cwd=cwd).stdout
    entries = []
    for record in filter(None, listing.split("\0")):
        meta, _, name = record.partition("\t")
        mode, kind_, obj = meta.split(" ")
        entries.append((mode, kind_, obj, name))
    return entries


def tag_triggered_workflows(cwd, commit):
    """Workflow files in ``commit``'s tree that a tag pointing at it would start. Raises when an
    entry cannot be read, parsed or ruled out: the caller holds the tag."""
    import yaml

    firing = []
    for mode, kind, obj, name in _workflow_entries(cwd, commit):
        regular = kind == "blob" and mode in _REGULAR_FILE_MODES
        if regular and name.lower().endswith(".md"):
            continue  # inert: GitHub reads only .yml and .yaml files as workflows
        if not regular or not name.lower().endswith((".yml", ".yaml")):
            raise ValueError(f"{WORKFLOW_DIR}/{name!r} ({mode} {kind}) is not a regular workflow file")
        data = yaml.safe_load(git(cwd, "cat-file", "blob", obj))
        if not isinstance(data, dict):
            raise ValueError(f"{name!r} is not a workflow mapping")
        # YAML 1.1 reads a bare ``on`` key as True.
        if fires_on_tags(data[True] if True in data else data.get("on")):
            firing.append(name)
    return firing


def workflow_state(repo, name):
    """The fork's state for one workflow file, ``unregistered`` on a 404. Raises on other errors."""
    res = gh(["api", f"repos/{repo}/actions/workflows/{quote(name, safe='')}"], check=False)
    if res.returncode != 0:
        if "HTTP 404" in (res.stderr or ""):
            return "unregistered"
        raise RuntimeError((res.stderr or res.stdout or "gh api failed")[-300:])
    return json.loads(res.stdout)["state"]


def unsafe_tags(cwd, repo, upstream_tags, names, state=workflow_state):
    """{tag: why} for the planned tags whose push would start a workflow on the fork. Only a
    disabled workflow is safe; a check that fails holds the tag (fail closed)."""
    held, states = {}, {}
    for name in names:
        try:
            blocking = []
            for workflow in tag_triggered_workflows(cwd, upstream_tags[name][1]):
                if workflow not in states:
                    states[workflow] = state(repo, workflow)
                if not states[workflow].startswith("disabled_"):
                    blocking.append(f"{workflow} ({states[workflow]})")
        except Exception as exc:  # health: allow BLE001 -- fail closed: an unchecked tag is never pushed
            held[name] = f"could not check its workflows: {_poll_error(exc)}"
            continue
        if blocking:
            held[name] = "would start " + ", ".join(blocking)
    return held


def push_tags(cwd, remote, names):
    """Push fetched Nous tags as new fork tags. No force: git refuses to replace an existing tag."""
    if not names:
        return [], []  # a refspec-less push would push the current branch
    res = run(["git", "push", "--porcelain", remote,
               *[f"{NOUS_TAG_NS}{name}:refs/tags/{name}" for name in names]], cwd=cwd, check=False)
    pushed, rejected = [], []
    for line in res.stdout.splitlines():
        flag, _, rest = line.partition("\t")
        name = rest.split("\t", 1)[0].rpartition(":refs/tags/")[2]
        if name in names:
            (rejected if flag == "!" else pushed).append(name)
    if res.returncode != 0 and not rejected:
        raise RuntimeError((res.stderr or res.stdout)[-400:])
    return pushed, rejected


def copy_tags(cwd, upstream, remote, roots, out, dry_run=False, repo=REPO_DEFAULT,
              state=workflow_state):
    """Copy the Nous release tags fork main (or the sync's cutoff) already contains."""
    upstream_tags = remote_release_tags(cwd, upstream)
    planned, pending, differs = plan_tags(cwd, upstream_tags, remote_release_tags(cwd, remote), roots)
    unsafe = unsafe_tags(cwd, repo, upstream_tags, planned, state)
    copy = [name for name in planned if name not in unsafe]
    fields = {"pending": pending, "differs": differs, "planned": planned,
              "unsafe": [{"tag": name, "reason": why} for name, why in unsafe.items()]}
    if dry_run or not copy:
        write_result(out, status="dry_run" if dry_run else ("held" if unsafe else "none"),
                     copied=[], **fields)
        return 1 if unsafe and not dry_run else 0
    git(cwd, "fetch", "--no-tags", "--quiet", upstream,
        *[f"refs/tags/{name}:{NOUS_TAG_NS}{name}" for name in copy])
    # Nous moved a tag between the listing and the fetch: copy only what was checked.
    moved = [name for name in copy if git(cwd, "rev-parse", NOUS_TAG_NS + name) != upstream_tags[name][0]]
    pushed, rejected = push_tags(cwd, remote, [name for name in copy if name not in moved])
    status = "rejected" if rejected or moved else ("held" if unsafe else "copied")
    write_result(out, status=status, copied=pushed, rejected=rejected + moved, **fields)
    return 0 if status == "copied" else 1


def pr_body(result, run_url, repo_url="https://github.com/NousResearch/hermes-agent"):
    return (
        f"Nous upstream sync (automated): merge NousResearch/hermes-agent "
        f"`{result['cutoff'][:12]}` ({result['commits']} commits) into fork main "
        f"`{result['base'][:12]}`. Merge commit, Nous stays an ancestor.\n\n"
        f"Cutoff SHA frozen at run start: `{result['cutoff']}`.\n"
        + _surface_note(result) +
        "Lands through the merge queue as a merge commit (the queue merges with MERGE).\n\n"
        f"Run: {run_url}\n\nOpened by the fork-nous-sync workflow.\n"
    ) + _label_note(result.get("needs_ci_reviewed") or []) + _copies_note(
        result.get("fork_copies_to_review") or [])


def _surface_note(result):
    taken = result.get("surface_taken_from_nous") or []
    regenerated = result.get("surface_regenerated")
    if not taken:
        note = "Clean merge, no conflicts."
    else:
        note = ("No conflicts outside the generated prompt-surface snapshot, which took Nous's "
                "copy of " + ", ".join(f"`{f}`" for f in taken) + ".")
    if regenerated:
        note += " `tests/fixtures/prompt_surface/` was re-rendered on the merged tree."
    return note + " "


def _label_note(reasons):
    if not reasons:
        return ""
    return ("\n**Needs the `ci-reviewed` label** before CI can pass. CI's label policy requires "
            "it for this sync: " + "; ".join(reasons) + ". The sync never labels its own PR. "
            "After labelling, arm auto-merge with the MERGE method.\n")


def _copies_note(copies):
    if not copies:
        return ""
    return ("\nFollow-up, not a blocker: Nous changed files the fork runs its own copy or wrapper of. "
            "Port what applies to: " + ", ".join(f"`{c}`" for c in copies) + ".\n")


def gh_json(args, check=True):
    res = gh(args, check=check)
    return json.loads(res.stdout) if res.stdout.strip() else None


# A failed poll is retried until the deadline: one API blip must not end a long wait.
_POLL_ERRORS = (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError, KeyError,
                TypeError)


def _poll_error(exc):
    return (str(getattr(exc, "stderr", "") or "") or str(exc))[-300:]


def poll(probe, timeout_s, interval_s=60, sleep=time.sleep, now=time.monotonic):
    """``(value, "")`` once ``probe()`` returns a value; ``("timeout", last error)`` after the
    deadline, the error empty when the last call worked."""
    deadline = now() + timeout_s
    error = ""
    while now() < deadline:
        try:
            value, error = probe(), ""
        except _POLL_ERRORS as exc:
            value, error = None, _poll_error(exc)
        if value:
            return value, ""
        sleep(interval_s)
    return "timeout", error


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
    """'success', 'red', 'timeout', or 'error' when the deadline passed with the API failing."""
    state, error = poll(lambda: check_state(repo, sha), timeout_s, interval_s, sleep, now)
    return "error" if error else state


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
                   encoding="utf-8", errors="replace", timeout=GH_TIMEOUT_S)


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


def arm(repo, pr, head, out, busy_timeout_s, sleep=time.sleep):
    """Step 1 of 3, on a fresh App token: arm auto-merge (MERGE) on the exact head, flipping the
    queue to MERGE first only if it uses another method. Status ``armed`` means wait-merge runs.

    Other armed or queued PRs only matter when the queue must be flipped: a flip would land
    them as merge commits too. A queue that already merges with MERGE takes the sync alongside
    them, so the idle wait (and its queue_busy result) is skipped. Every write of ``out``
    records whether the queue is flipped, so finalize restores it even if this step dies.
    """
    state = {"pr": pr, "head": head, "flipped": False, "original_method": None}

    def save(status, **extra):
        write_result(out, status=status, **state, **extra)

    save("error", detail="arm did not finish")
    try:
        rs = find_queue_ruleset(repo)
        if queue_method(rs) != "MERGE":
            deadline = time.monotonic() + busy_timeout_s
            while other_armed_prs(repo, pr):
                if time.monotonic() > deadline:
                    return save("queue_busy")
                sleep(60)
            # Read again after the wait: the method may have changed meanwhile.
            rs = find_queue_ruleset(repo)
        state["original_method"] = queue_method(rs)
        if state["original_method"] != "MERGE":
            # Re-check right before the flip: a PR may have been queued while we waited.
            if other_armed_prs(repo, pr):
                return save("queue_busy")
            # Recorded before the PUT: one that times out may still have landed.
            state["flipped"] = True
            save("error", detail="the queue flip did not finish")
            try:
                put_ruleset(repo, rs["id"], ruleset_with_method(rs, "MERGE"))
            except subprocess.CalledProcessError as exc:
                state["flipped"] = False  # GitHub refused the write: nothing changed
                return save("needs_host_merge", detail=(exc.stderr or "")[-300:])
        gh(["pr", "merge", str(pr), "-R", repo, "--auto", "--merge", "--match-head-commit", head])
        save("armed")
    except Exception as exc:  # health: allow BLE001 -- arm boundary: report any failure; finalize restores a flipped queue
        traceback.print_exc()
        save("error", detail=_poll_error(exc))


def pr_state(repo, pr):
    return gh_json(["pr", "view", str(pr), "-R", repo, "--json", "state"])["state"]


def wait_merge(repo, pr, out, timeout_s, interval_s=60, sleep=time.sleep, now=time.monotonic):
    """Step 2 of 3, on the job's own token (it lasts the whole job): wait for the queue."""
    def probe():
        state = pr_state(repo, pr)
        return state if state in ("MERGED", "CLOSED") else None

    state, error = poll(probe, timeout_s, interval_s, sleep, now)
    status = {"MERGED": "merged", "CLOSED": "closed"}.get(state, "timeout")
    write_result(out, status=status, pr=pr, **({"detail": error} if error else {}))


def _read_json(path):
    path = Path(path)
    return json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}


def finalize(repo, pr, head, armed_path, waited_path, out):
    """Step 3 of 3, on a fresh App token; runs after a failed, timed-out or cancelled step too.

    Disables auto-merge unless the PR merged, restores a flipped queue and writes the result.
    """
    armed, waited = _read_json(armed_path), _read_json(waited_path)
    status = armed.get("status") or "error"
    extra = {"detail": armed["detail"]} if armed.get("detail") else {}
    if status == "armed":
        status = {"merged": "merged", "closed": "merge_timeout",
                  "timeout": "merge_timeout"}.get(waited.get("status"), "error")
        if not waited:
            extra["detail"] = "the queue wait wrote no result"
        elif waited.get("detail"):
            extra["detail"] = waited["detail"]
    if status != "merged" and armed.get("status") in ("armed", "error"):
        try:
            if pr_state(repo, pr) == "MERGED":  # merged after the wait gave up
                status = "merged"
        except _POLL_ERRORS as exc:
            print(f"could not read the PR state: {_poll_error(exc)}", file=sys.stderr)
        if status != "merged":
            gh(["pr", "merge", str(pr), "-R", repo, "--disable-auto"], check=False)
    flipped = bool(armed.get("flipped"))
    original = armed.get("original_method")
    if flipped:
        try:
            rs = find_queue_ruleset(repo)
            put_ruleset(repo, rs["id"], ruleset_with_method(rs, original))
            now = queue_method(find_queue_ruleset(repo))
            if now != original:
                print(f"ruleset NOT restored: {now}", file=sys.stderr)
                status = "ruleset_restore_failed"
        except Exception as exc:  # health: allow BLE001 -- a failed restore must be reported, never lose the result artifact
            traceback.print_exc()
            print(f"ruleset restore raised: {exc}", file=sys.stderr)
            status = "ruleset_restore_failed"
            extra["restore_error"] = _poll_error(exc)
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
    tags = load_artifact_json(art, "tags.json", required=False)
    status = merge.get("status") or "error"
    if status == "ready":
        if plugins_job != "success":
            status = plugins.get("status") or "plugin_imports_red"
        else:
            status = publish.get("status") or "error"
    return {"status": status, "run_url": run_url,
            "cutoff": merge.get("cutoff"), "commits": merge.get("commits"),
            "conflict_files": merge.get("conflict_files", []),
            "surface_regenerates": merge.get("surface_regenerates", []),
            "new_workflows": merge.get("new_workflows", []),
            "fork_copies_to_review": merge.get("fork_copies_to_review", []),
            "needs_ci_reviewed": merge.get("needs_ci_reviewed", []),
            "pr": publish.get("pr"), "plugins": plugins, "tags": tags}


def result_summary(result):
    """Markdown for the run summary: the status, the label note when one applies, the JSON."""
    head = "### Nous sync: " + result["status"] + "\n\n"
    labels = result.get("needs_ci_reviewed") or []
    if labels and result["status"] not in ("noop", "merged"):
        pr = f"PR #{result['pr']}" if result.get("pr") else "the sync PR"
        head += (f"**{pr} needs the `ci-reviewed` label**: CI's label policy requires it for "
                 "this sync, so a red or pending review-label gate is expected until a maintainer "
                 "adds it, then arms auto-merge with MERGE. Why: " + "; ".join(labels) + "\n\n")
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
    rs = sub.add_parser("regenerate-surface")
    rs.add_argument("--cwd", default=".")
    rs.add_argument("--result", required=True)
    rs.add_argument("--python", default="", help="a Hermes runtime interpreter; empty when none")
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
    a.add_argument("--busy-timeout-min", type=int, default=20)
    wm = sub.add_parser("wait-merge")
    wm.add_argument("--repo", default=REPO_DEFAULT)
    wm.add_argument("--pr", type=int, required=True)
    wm.add_argument("--out", required=True)
    wm.add_argument("--merge-timeout-min", type=int, default=150)
    f = sub.add_parser("finalize")
    f.add_argument("--repo", default=REPO_DEFAULT)
    f.add_argument("--pr", type=int, required=True)
    f.add_argument("--head", required=True)
    f.add_argument("--armed", required=True)
    f.add_argument("--waited", required=True)
    f.add_argument("--out", required=True)
    t = sub.add_parser("copy-tags")
    t.add_argument("--cwd", default=".")
    t.add_argument("--upstream", required=True)
    t.add_argument("--remote", default="origin")
    t.add_argument("--repo", default=REPO_DEFAULT)
    t.add_argument("--root", action="append", required=True,
                   help="a commit whose history may hold a copied tag (repeatable)")
    t.add_argument("--out", required=True)
    t.add_argument("--dry-run", action="store_true")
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


def _cmd_regenerate_surface(args):
    regenerate_surface(args.cwd, args.result, args.python)
    return 0


def _cmd_pr_body(args):
    res = json.loads(Path(args.result).read_text(encoding="utf-8-sig"))
    print(pr_body(res, args.run_url))
    return 0


def _cmd_wait_ci(args):
    state = wait_ci(args.repo, args.sha, args.timeout_min * 60)
    status = {"success": "green", "red": "ci_red", "timeout": "ci_timeout", "error": "error"}[state]
    write_result(args.out, status=status, head=args.sha)
    return 0 if state == "success" else 1


def _cmd_plugin_imports(args):
    return plugin_imports(args.core, args.switchroom, args.private, args.out,
                          args.require_private)


def _cmd_arm(args):
    arm(args.repo, args.pr, args.head, args.out, args.busy_timeout_min * 60)
    return 0


def _cmd_wait_merge(args):
    wait_merge(args.repo, args.pr, args.out, args.merge_timeout_min * 60)
    return 0


def _cmd_copy_tags(args):
    try:
        return copy_tags(args.cwd, args.upstream, args.remote, args.root, args.out, args.dry_run,
                         args.repo)
    except Exception as exc:  # health: allow BLE001 -- report boundary: the result artifact must say why
        traceback.print_exc()
        write_result(args.out, status="error", reason=_poll_error(exc))
        return 1


def _cmd_finalize(args):
    finalize(args.repo, args.pr, args.head, args.armed, args.waited, args.out)
    return 0


_COMMANDS = {
    "try-merge": _cmd_try_merge,
    "regenerate-surface": _cmd_regenerate_surface,
    "pr-body": _cmd_pr_body,
    "wait-ci": _cmd_wait_ci,
    "plugin-imports": _cmd_plugin_imports,
    "arm": _cmd_arm,
    "wait-merge": _cmd_wait_merge,
    "finalize": _cmd_finalize,
    "copy-tags": _cmd_copy_tags,
    "build-result": _cmd_build_result,
}


if __name__ == "__main__":
    raise SystemExit(main())
