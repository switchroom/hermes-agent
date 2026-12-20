"""Fork-only: which changes run switchroom's Linear lanes, and the gate that can be required."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.ci import fork_linear_lanes_scope as scope

WORKFLOW = ROOT / ".github/workflows/fork-linear-lanes.yml"

# What #446 (the change that broke the Linear input proof at three pin PRs) touched in Core.
INCIDENT_446 = [
    "gateway/run_shutdown.py",
    "gateway/session_authority.py",
    "gateway/session_settlement_recovery.py",
]


@pytest.mark.parametrize(
    "paths",
    [
        INCIDENT_446,
        ["hermes_cli/kanban_db.py"],
        ["tools/kanban_tools.py"],
        ["agent/delegation_context.py"],
        ["persistence/sqlite/workers/_lifecycle.py"],  # loaded dynamically, not by a static import
        ["run_agent.py"],
        ["uv.lock"],
        ["pyproject.toml"],
        ["locales/en.yaml"],
        ["plugins/memory/__init__.py"],
        ["plugins/platforms/a2a/protocol.py"],  # imported by switchroom's origin scenarios
        ["plugins/model-providers/openai/__init__.py"],  # loaded by the plugin loader
        ["tests/gateway/fixtures/local_recovery_probe.py"],  # imported by the native journey proof
        ["tests/waiting.py"],
        ["scripts/releases/versioning.py"],  # imported by hermes_cli.release_channels
        ["docs/x.md", "gateway/platforms/base.py"],
        [".github/workflows/fork-linear-lanes.yml"],
        ["scripts/ci/fork_linear_lanes_scope.py"],
    ],
)
def test_a_change_to_core_the_linear_lanes_load_runs_them(paths: list[str]) -> None:
    assert scope.decide("pull_request", paths).run is True
    assert scope.decide("merge_group", paths).run is True


@pytest.mark.parametrize(
    "paths",
    [
        ["README.md"],
        ["apps/desktop/src/app/hooks/use-keybinds.ts"],
        ["web/src/main.tsx", "ui-tui/src/app.tsx", "website/docs/x.md"],
        ["tests/agent/test_turn_loop.py", "tests/hermes_cli/test_config.py"],
        ["skills/foo/SKILL.md", "optional-skills/bar/SKILL.md"],
        ["scripts/ci/fork_queue_reuse.py", ".github/workflows/fork-ci.yml"],
        ["docs/switchroom-fork.md", "Dockerfile", "LICENSE", "AGENTS.md", "README.zh-CN.md", "justfile"],
    ],
)
def test_a_change_the_lanes_never_load_skips_them(paths: list[str]) -> None:
    assert scope.decide("pull_request", paths).run is False


@pytest.mark.parametrize(
    ("event", "paths"),
    [
        ("pull_request", None),  # diff unknown
        ("pull_request", []),
        ("merge_group", None),  # queue base could not be fetched
        ("pull_request", ["brand_new_package/__init__.py"]),  # unknown top-level directory
        ("pull_request", [".python-version"]),  # unknown root file
        ("pull_request", ["hermes"]),
        ("workflow_dispatch", ["README.md"]),
        ("push", ["README.md"]),
    ],
)
def test_any_doubt_runs(event: str, paths: list[str] | None) -> None:
    assert scope.decide(event, paths).run is True


def test_scope_reads_the_diff_between_two_commits(tmp_path: Path) -> None:
    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True, text=True).stdout.strip()

    git("init", "-q")
    git("config", "user.email", "ci@example.invalid")
    git("config", "user.name", "ci")
    (tmp_path / "README.md").write_text("a\n")
    git("add", "-A")
    git("commit", "-qm", "base")
    base = git("rev-parse", "HEAD")
    (tmp_path / "README.md").write_text("b\n")
    git("commit", "-qam", "docs")
    assert scope.changed_paths(tmp_path, base, "HEAD") == ["README.md"]
    assert scope.decide("pull_request", scope.changed_paths(tmp_path, base, "HEAD")).run is False
    (tmp_path / "gateway").mkdir()
    (tmp_path / "gateway/session_authority.py").write_text("import gateway.run\n")
    git("add", "-A")
    git("commit", "-qm", "core")
    assert scope.decide("pull_request", scope.changed_paths(tmp_path, base, "HEAD")).run is True
    assert scope.changed_paths(tmp_path, "not-a-sha", "HEAD") is None


def _tree(files: dict[Path, str]) -> None:
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)


def test_derive_follows_imports_from_the_public_lanes_and_flags_drift(tmp_path: Path) -> None:
    agent, public = tmp_path / "agent", tmp_path / "switchroom"
    _tree({
        agent / "gateway/__init__.py": "",
        agent / "gateway/session_authorities.py": "from . import session_settlement_recovery\n",
        agent / "gateway/session_settlement_recovery.py": "def f():\n    import newpkg.core\n",
        agent / "newpkg/__init__.py": "",
        agent / "newpkg/core.py": "",
        agent / "agent/__init__.py": "",
        agent / "agent/unreached.py": "",
        public / "plugins/linear/__init__.py": "from gateway.session_authorities import x\n",
        public / "plugins/linear/tests/test_x.py": "import agent.unreached\n",  # plugin tests are not lanes
        public / "tests/test_linear_x.py": "",
    })
    assert scope.closure(agent, public) == {
        "gateway/__init__.py",
        "gateway/session_authorities.py",
        "gateway/session_settlement_recovery.py",
        "newpkg/__init__.py",
        "newpkg/core.py",
    }
    # newpkg/ is imported by the lanes but not in scope: derive reports it and fails.
    assert scope.derive(agent, public) == 1
    (agent / "gateway/session_settlement_recovery.py").write_text("")
    assert scope.derive(agent, public) == 0


def test_derive_walks_namespace_packages_and_this_trees_sys_path_dirs(tmp_path: Path) -> None:
    agent, public = tmp_path / "agent", tmp_path / "switchroom"
    _tree({
        # plugins/platforms has no __init__.py: a namespace package.
        agent / "plugins/__init__.py": "",
        agent / "plugins/platforms/a2a/__init__.py": "from . import protocol\n",
        agent / "plugins/platforms/a2a/protocol.py": "",
        agent / "tests/__init__.py": "",
        agent / "tests/waiting.py": "",
        agent / "tests/gateway/fixtures/local_recovery_probe.py": "import tests.waiting\n",
        agent / "tests/agent/helper.py": "",
        public / "tests/test_linear_origin_native.py": "from plugins.platforms.a2a import protocol\n",
        public / "tests/test_linear_native_work_journey.py": (
            "import sys\n"
            "sys.path.insert(0, str(source / 'tests' / 'gateway' / 'fixtures'))\n"
            "sys.path.insert(0, str(ROOT / 'tests'))\n"  # switchroom's own tests dir, not this tree's
            "from local_recovery_probe import daemon\n"
            "import helper\n"
        ),
    })
    assert scope.closure(agent, public) == {
        "plugins/__init__.py",
        "plugins/platforms/a2a/__init__.py",
        "plugins/platforms/a2a/protocol.py",
        "tests/gateway/fixtures/local_recovery_probe.py",
        "tests/__init__.py",
        "tests/waiting.py",
    }
    assert scope.derive(agent, public) == 0


def _workflow() -> dict:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))


def test_the_gate_always_reports_on_prs_and_queue_entries() -> None:
    wf = _workflow()
    triggers = wf.get("on") or wf[True]  # PyYAML reads the bare `on` key as True
    # No path filter: a required check that never starts would leave a PR pending forever.
    assert triggers["pull_request"] is None
    assert triggers["merge_group"] == {"types": ["checks_requested"]}
    gate = wf["jobs"]["pass"]
    assert gate["name"] == "Linear plugin lanes pass"
    assert gate["if"] == "always()"
    assert gate["needs"] == ["scope", "leg"]
    assert wf["jobs"]["leg"]["if"] == "needs.scope.outputs.run == 'true'"


def test_every_leg_runs_switchrooms_own_leg_script_against_this_checkout() -> None:
    leg = _workflow()["jobs"]["leg"]
    assert leg["strategy"]["matrix"]["include"] == "${{ fromJSON(needs.scope.outputs.legs) }}"
    assert leg["strategy"]["fail-fast"] is False
    run = [s["run"] for s in leg["steps"] if s.get("name") == "Real-Agent proofs"]
    assert run == ['scripts/run-runtime-leg.sh "$LANE" "$SHARD" "$GITHUB_WORKSPACE/agent-source"']
    assert all(s["with"]["persist-credentials"] is False for s in leg["steps"] if "checkout" in s.get("uses", ""))
