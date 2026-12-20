"""Fork-only: the fork-side allowlist for the size and complexity ratchets.

A house line inside a Nous-owned module must not force a move, an extraction or an in-file allow
comment in Nous's code, so the allowance is a table in ``scripts/code_health/fork_allow.py``. It can
excuse a structural metric on one named unit and nothing else.
"""

from __future__ import annotations

import json
from pathlib import Path

from scripts.code_health import fork_allow
from scripts.code_health.fork_cli import run
from scripts.code_health.model import MODULE_SCOPE
from tests.scripts.test_code_health import _LEGACY, _SWALLOW, _commit, _repo

REPO = Path(__file__).resolve().parents[2]
_GROWN = _LEGACY + "    if x == 99:\n        return 99\n"


def test_a_listed_unit_may_exceed_its_cap_and_the_run_says_why(tmp_path, capsys, monkeypatch):
    repo, base = _repo(tmp_path)
    head = _commit(repo, {"pkg/a.py": _GROWN + "\n\n" + _SWALLOW})
    assert run(repo, base, head) == 1
    assert "pkg/a.py" in capsys.readouterr().out

    monkeypatch.setattr(fork_allow, "ALLOW", {("pkg/a.py", "CC", "legacy"): "Nous function, one house branch"})
    assert run(repo, base, head) == 0
    out = capsys.readouterr().out
    assert "fork allowlist" in out and "Nous function, one house branch" in out


def test_an_entry_excuses_only_its_own_unit(tmp_path, capsys, monkeypatch):
    repo, base = _repo(tmp_path)
    twin = _GROWN.replace("def legacy", "def twin")
    head = _commit(repo, {"pkg/a.py": _GROWN + "\n\n" + _SWALLOW, "pkg/b.py": twin})
    monkeypatch.setattr(fork_allow, "ALLOW", {("pkg/a.py", "CC", "legacy"): "listed"})
    assert run(repo, base, head) == 1
    out = capsys.readouterr().out
    assert "pkg/b.py" in out.split("Allowed by comment")[0]


def test_a_pattern_rule_cannot_be_waived_from_the_table(tmp_path, capsys, monkeypatch):
    repo, base = _repo(tmp_path)
    swallow_more = _SWALLOW.replace("def other", "def another")
    head = _commit(repo, {"pkg/a.py": _LEGACY + "\n\n" + _SWALLOW + "\n\n" + swallow_more})
    monkeypatch.setattr(fork_allow, "ALLOW", {
        ("pkg/a.py", rule, "another"): "must be ignored" for rule in ("BLE001", "S110")})
    assert run(repo, base, head) == 1
    assert "must be ignored" not in capsys.readouterr().out


def test_every_shipped_entry_names_a_real_file_a_structural_rule_and_a_reason():
    assert fork_allow.ALLOW
    for (path, rule, scope), reason in fork_allow.ALLOW.items():
        assert (REPO / path).is_file(), path
        assert rule in fork_allow.ALLOWABLE_RULES, (path, rule)
        assert (scope == MODULE_SCOPE) == (rule == "FILE_LINES"), (path, rule, scope)
        assert reason.strip(), (path, rule)


def _ty(path: str, rule: str, message: str) -> dict:
    return {"check_name": rule, "description": f"{rule}: {message}", "severity": "major",
            "location": {"path": path, "positions": {"begin": {"line": 7}}}}


def test_a_grandfathered_nous_type_error_leaves_the_report_and_a_house_one_stays():
    nous = _ty("gateway/x.py", "missing-attribute", "Object of type `Self@f` has no attribute `g`")
    same_text_elsewhere = _ty("gateway/house.py", "missing-attribute", "Object of type `Self@f` has no attribute `g`")
    other = _ty("gateway/x.py", "invalid-argument-type", "bad argument")
    table = frozenset({("gateway/x.py", "missing-attribute", "Object of type `Self@f` has no attribute `g`")})
    kept = json.loads(fork_allow.drop_grandfathered_ty(json.dumps([nous, same_text_elsewhere, other]), table))
    assert kept == [same_text_elsewhere, other]


def test_a_report_the_gate_cannot_read_is_passed_through_untouched():
    for report in ("", "not json", '{"check_name": "x"}'):
        assert fork_allow.drop_grandfathered_ty(report) == report


def test_every_grandfathered_type_error_names_a_real_file():
    for path, rule, message in fork_allow.TY_GRANDFATHERED:
        assert (REPO / path).is_file(), path
        assert rule and message, path
