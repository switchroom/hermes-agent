"""Fork-only: the patch register check reports every way the register and the diff disagree."""

from __future__ import annotations

from scripts import fork_patches


def _entry(name: str, *paths: str) -> dict:
    return {"id": name, "reason": "r", "exit": "e", "paths": list(paths)}


def test_a_register_that_matches_the_diff_has_no_problems() -> None:
    assert fork_patches.problems([_entry("a", "x.py"), _entry("b", "y.py")], {"x.py", "y.py"}) == []


def test_every_mismatch_is_reported() -> None:
    entries = [_entry("a", "x.py", "gone.py"), _entry("a", "x.py"), dict(_entry("c", "z.py"), exit="")]
    found = "\n".join(fork_patches.problems(entries, {"x.py", "new.py", "z.py"}))
    for expected in ("new.py: edited, but in no entry", "gone.py: listed in a, but not edited",
                     "x.py: listed in both", "a: id used twice", "c: empty exit"):
        assert expected in found
