"""Report fork fixes worth retesting at the frozen Nous cutoff. Never edit a tree or a PR."""
from __future__ import annotations

import json
import re
import subprocess
import sys
import urllib.request
from pathlib import Path

UPSTREAM = "NousResearch/hermes-agent"
# Public PR, local behaviour, paths carrying the fix, regression tests to run on both trees.
WATCH = (
    (154878, "Resume interrupted turns", ("gateway/session_authorities.py",),
     "tests/gateway/test_drain_interrupted_native_turn_resume.py"),
    (126895, "Text before voice", ("gateway/platforms/base.py", "gateway/platforms/auto_tts_delivery.py"),
     "tests/gateway/test_auto_voice_reply_text_first.py"),
    (123873, "Slack thread replay", ("plugins/platforms/slack/adapter.py",),
     "tests/gateway/test_slack_thread_root_replay.py"),
    (164715, "Speech rendering", ("speech/synthesis/text_normalize.py",),
     "tests/speech/test_tts_spoken_render_golden.py tests/speech/test_tts_text_normalize_linear_time.py"),
    (164732, "Read-only config and publication", ("pm/publication.py", "pm/plugin_eviction.py"),
     "tests/pm/test_publication_readonly_config.py tests/pm/test_publication_unwritable_config.py"),
    (133468, "PTY output drain", ("terminal_backends/process_registry.py",),
     "tests/terminal_backends/test_process_registry_reader_fixes.py"),
    # Issues #101868, #128987, #149942, #124885; #101924 was closed unmerged, so #128989 is the live PR.
    (128989, "Intent-ack nudge waits on user", ("agent/agent_runtime_helpers.py", "agent/turn_final_response.py"),
     "tests/agent/test_fork_intent_ack_waiting_on_user.py"),
)


def pull(number):
    url = f"https://api.github.com/repos/{UPSTREAM}/pulls/{number}"
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(request, timeout=8) as response:
        return json.load(response)


def git_status(*args):
    result = subprocess.run(["git", *args], check=False, capture_output=True, timeout=15)
    if result.returncode not in (0, 1):
        raise RuntimeError("Git could not compare revisions")
    return result.returncode


def verdict(pr, cutoff, candidate, paths, compare=git_status):
    if not pr["merged"]:
        return "Open" if pr["state"] == "open" else "Closed without merge"
    sha = pr["merge_commit_sha"]
    if not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{40}", sha):
        return "Unknown merge commit"
    if compare("merge-base", "--is-ancestor", sha, cutoff):
        return "Outside cutoff"
    if compare("diff", "--quiet", cutoff, candidate, "--", *paths):
        return "Retest"
    return "Paths match"


def report(merge, lookup=pull, compare=git_status):
    cutoff = merge["cutoff"]
    candidate = merge.get("head") or merge["base"]
    lines = [
        "### Upstream fixes to review",
        f"Comparing Nous `{cutoff[:12]}` with `{candidate[:12]}`.",
        "Retest matching behaviour on both revisions before removing any patch.",
        "A merged PR alone does not establish parity.",
        "",
        "| Fix | Upstream | Result | Regression tests |",
        "| --- | --- | --- | --- |",
    ]
    for number, name, paths, tests in WATCH:
        try:
            result = verdict(lookup(number), cutoff, candidate, paths, compare)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, subprocess.TimeoutExpired):
            result = "Unavailable"
        link = f"[#{number}](https://github.com/{UPSTREAM}/pull/{number})"
        evidence = " ".join(f"`{path}`" for path in tests.split()) if result == "Retest" else ""
        lines.append(f"| {name} | {link} | {result} | {evidence} |")
    return "\n".join(lines)


if __name__ == "__main__":
    print(report(json.loads(Path(sys.argv[1]).read_text(encoding="utf-8-sig"))))
