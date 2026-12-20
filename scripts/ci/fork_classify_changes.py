#!/usr/bin/env python3
"""Fork-only entry point for the change classifier (wraps ``scripts/ci/classify_changes.py``).

The fork's detect action runs this file. Nous's classifier decides every Nous lane and stays
byte-identical to Nous; this file adds the lanes only the fork reads and applies the fork's
image and upgrade policy on top:

``mcp_catalog`` / ``ci_review``  review gates (``scripts/ci/fork_review_files.py``)
``installer``                    the Windows installer suites
``os_tests``                     OS-specific surfaces, so a Linux-only diff skips other runners
``upgrade``                      the upgrade suite (``scripts/ci/ci_policy.py`` narrows it)

    printf '%s\\n' "$CHANGED" | python3 -m scripts.ci.fork_classify_changes

Every other name (``changed_paths``, ``_SHARED_HUBS``, ...) resolves to Nous's module, so code
that needs the classifier's tables can import this module in its place.
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from hermes_agent.compat.paths import original_path
from scripts.ci import classify_changes as upstream
from scripts.ci.ci_policy import apply_fork_classification, is_agent_instruction, is_fork
from scripts.ci.fork_review_files import ci_review_files, review_lanes
from scripts.ci.list_os_marked_tests import file_gates_on

# Fork-only Windows installer lane retained alongside upstream bootstrap checks.
_INSTALLER_PATHS = ("scripts/tests/",)
_INSTALLER_FILES = {"scripts/install.ps1", "scripts/install.cmd"}

# OS-specific surfaces. Upstream OS lanes ride on python; the fork consumes
# os_tests so a Linux-only diff skips macOS and Windows runners.
_OS_PATH_FRAGMENTS = (
    "windows", "win32", "winpty", "win_pty", "macos", "darwin", "powershell",
    "platform", "desktop-update", "clipboard", "keychain",
    "launchd", "wsl", "msys", "appdata",
)
_OS_TESTS_FILES = {
    "tests/conftest.py",
    "pyproject.toml",
    "uv.lock",
    "scripts/ci/list_os_marked_tests.py",
}
_OS_MARKER_RE = re.compile(r"\b(?:windows_only|macos_only)\b")
_SHARED_NATIVE_RUNTIME_PATHS = (
    "hermes_cli/update_", "hermes_cli/local_runtime/", "pm/",
    "tools/environments/", "hermes_platform/", "scripts/build/launcher",
)
_SHARED_NATIVE_RUNTIME_FILES = {
    "hermes_cli/update_cmd.py", "hermes_cli/update.py",
    "hermes_cli/_launchers.py", "hermes_cli/relaunch.py", "hermes_cli/runtime_paths.py",
    "scripts/build/mint_launchers.py",
}


def __getattr__(name: str):
    """Anything this file does not define is Nous's (module ``__getattr__``, PEP 562)."""
    return getattr(upstream, name)


def _is_installer(p: str) -> bool:
    return p.startswith(_INSTALLER_PATHS) or p in _INSTALLER_FILES


def _is_os_marked_test(p: str, root: Path) -> bool:
    if not (p.startswith("tests/") and p.endswith(".py")):
        return False
    try:
        body = (root / p).read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return True
    return bool(_OS_MARKER_RE.search(body)) or any(
        file_gates_on(body, host) for host in ("macos", "windows")
    )


def _is_os_specific(p: str, root: Path) -> bool:
    if (_is_installer(p) or upstream._is_desktop_updater(p) or p in _OS_TESTS_FILES
            or p in _SHARED_NATIVE_RUNTIME_FILES or p.startswith(_SHARED_NATIVE_RUNTIME_PATHS)):
        return True
    if upstream._py_irrelevant(p):
        return False
    lowered = p.lower()
    return any(fragment in lowered for fragment in _OS_PATH_FRAGMENTS) or _is_os_marked_test(p, root)


def _runs_every_lane(files: list[str]) -> bool:
    """Nous's fail-open rule: no diff, or a CI definition changed, turns every lane on."""
    return not files or any(f.startswith(".github/") or f in upstream._CI_CONFIG_FILES for f in files)


def classify(files: list[str], run_e2e: bool = False, *, fork: bool = False,
             root: Path | None = None) -> dict[str, bool]:
    """Nous's lanes for ``files`` plus the fork's lanes.

    ``run_e2e`` is the pull request's ``run-e2e`` label. ``fork`` applies the maintained fork's
    narrower upgrade and image policy. ``root`` is the checkout changed paths are relative to.
    """
    root = root or _REPO_ROOT
    lanes = upstream.classify(files, run_e2e)
    files = [original_path(f.strip()) for f in files if f.strip()]
    if fork and any(is_agent_instruction(Path(f)) for f in files):
        lanes["python"] = True
    lanes.update(review_lanes(files))
    lanes["installer"] = any(_is_installer(f) for f in files)
    lanes["os_tests"] = any(_is_os_specific(f, root) for f in files)
    lanes["upgrade"] = True
    if _runs_every_lane(files):
        # mcp_catalog stays path-gated: it is not needed unless those files are modified.
        lanes["ci_review"] = True
        lanes["installer"] = True
        lanes["os_tests"] = True
    return apply_fork_classification(files, lanes) if fork else lanes


def main() -> int:
    lines = sys.stdin.read().splitlines()
    if not is_fork() and not any(f.strip() for f in lines):
        recovered = upstream.pull_request_changed_files()
        if recovered:
            print(
                f"compare API returned no files; recovered {len(recovered)} "
                "path(s) from the pull request files endpoint",
                file=sys.stderr,
            )
            lines = recovered
    files = upstream.changed_paths(lines)
    lanes = classify(files, run_e2e=upstream.RUN_E2E_LABEL in upstream.pull_request_labels(),
                     fork=is_fork())
    out = "\n".join([
        *(f"{key}={str(value).lower()}" for key, value in lanes.items()),
        f"ci_review_files={json.dumps(ci_review_files(files))}",
    ])
    if dest := os.environ.get("GITHUB_OUTPUT"):
        with open(dest, "a", encoding="utf-8") as fh:
            fh.write(out + "\n")
    print(out)  # echo for local runs + CI step logs
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
