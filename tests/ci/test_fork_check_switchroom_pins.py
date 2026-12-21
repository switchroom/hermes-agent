"""Fork-only: a Switchroom action pin must be a commit on Switchroom main, never a PR head."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts.ci import fork_check_switchroom_pins as pins

ON_MAIN = "1" * 40
PR_HEAD = "2" * 40


def write(tmp: Path, name: str, *refs: str) -> None:
    steps = "".join(
        f"      - uses: switchroom/switchroom/.github/actions/release-tools@{ref} # note\n" for ref in refs
    )
    (tmp / name).write_text(f"jobs:\n  a:\n    steps:\n{steps}      - uses: actions/checkout@{'3' * 40}\n",
                            encoding="utf-8")


class Compare:
    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.calls: list[str] = []

    def __call__(self, path: str) -> Any:
        self.calls.append(path)
        ref = path.split("/compare/main...", 1)[1].split("?", 1)[0]
        answer = self.answers[ref]
        if isinstance(answer, Exception):
            raise answer
        return {"status": answer}


@pytest.mark.parametrize("status", ["identical", "behind"])
def test_a_pin_on_main_passes_and_each_commit_is_compared_once(tmp_path: Path, status: str) -> None:
    write(tmp_path, "a.yml", ON_MAIN, ON_MAIN)
    write(tmp_path, "b.yaml", ON_MAIN)
    api = Compare({ON_MAIN: status})
    assert pins.main([], api, tmp_path) == 0
    assert api.calls == [f"repos/switchroom/switchroom/compare/main...{ON_MAIN}?per_page=1"]


@pytest.mark.parametrize("status", ["diverged", "ahead", None])
def test_a_pull_request_head_or_unrelated_commit_fails(tmp_path: Path, status: Any,
                                                       capsys: pytest.CaptureFixture[str]) -> None:
    # A squash-merged PR's head stays off main (diverged); an unmerged one is ahead of it.
    write(tmp_path, "a.yml", ON_MAIN, PR_HEAD)
    assert pins.main([], Compare({ON_MAIN: "behind", PR_HEAD: status}), tmp_path) == 1
    err = capsys.readouterr().err
    assert PR_HEAD in err and "a.yml" in err and ON_MAIN not in err


def test_a_branch_or_tag_ref_and_an_unreadable_answer_fail(tmp_path: Path) -> None:
    write(tmp_path, "a.yml", "main")
    assert pins.main([], Compare({}), tmp_path) == 1
    write(tmp_path, "a.yml", ON_MAIN)
    assert pins.main([], Compare({ON_MAIN: RuntimeError("gh: Not Found (HTTP 404)")}), tmp_path) == 1


def test_this_repository_pins_every_switchroom_action_and_the_guard_runs_it() -> None:
    found = pins.pinned(ROOT / ".github/workflows")
    uses = [use for names in found.values() for use in names]
    assert any(use.startswith("release-handoff.yml: ") for use in uses)
    assert any(use.startswith("fork-agent-image.yml: ") for use in uses)
    steps = yaml.safe_load((ROOT / ".github/workflows/fork-repo-guards.yml").read_text(encoding="utf-8"))[
        "jobs"]["guards"]["steps"]
    step = next(s for s in steps if s.get("run") == "python3 scripts/ci/fork_check_switchroom_pins.py")
    assert step["if"] == "${{ !cancelled() }}"  # every event, merge queue included
    assert step["env"] == {"GH_TOKEN": "${{ github.token }}"}
