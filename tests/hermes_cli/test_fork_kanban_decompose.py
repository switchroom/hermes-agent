"""Tests for the decomposer module + `hermes kanban decompose` CLI surface.

The auxiliary LLM client is mocked — no network calls. Tests exercise the
prompt plumbing, response parsing, DB writes (via the real DB helper),
and the assignee-fallback logic.
"""

from __future__ import annotations

import json as jsonlib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_decompose as decomp


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _fake_aux_response(content: str):
    resp = MagicMock()
    resp.choices = [MagicMock()]
    resp.choices[0].message.content = content
    return resp


def _mock_client_returning(content: str):
    client = MagicMock()
    client.chat.completions.create = MagicMock(return_value=_fake_aux_response(content))
    return client


def _patch_aux_client(content: str, *, model: str = "test-model"):
    # decompose_task now routes through call_llm (see #35566) — mock it at
    # the source module so task config, extra_body, and retries stay out of
    # unit-test scope.
    return patch(
        "agent.auxiliary_client.call_llm",
        return_value=_fake_aux_response(content),
    )


def _patch_list_profiles(names: list[str]):
    """Pretend the named profiles exist. The decomposer uses
    profiles_mod.list_profiles() to build the roster + valid-set, and
    profiles_mod.profile_exists() to resolve orchestrator/default."""
    from types import SimpleNamespace
    fake_profiles = [
        SimpleNamespace(
            name=n, is_default=(i == 0), description=f"desc for {n}",
            description_auto=False, model="m", provider="p", skill_count=1,
        )
        for i, n in enumerate(names)
    ]
    return [
        patch("hermes_cli.profiles.list_profiles", return_value=fake_profiles),
        patch("hermes_cli.profiles.profile_exists", side_effect=lambda x: x in names),
        patch("hermes_cli.profiles.get_active_profile_name", return_value=names[0] if names else "default"),
    ]


def _block_loop_parked_triage(conn) -> str:
    """A worker card the needs_input loop breaker routed to triage (HF-750)."""
    tid = kb.create_task(conn, title="worker asks twice", assignee="worker")
    for attempt in range(kb.BLOCK_RECURRENCE_LIMIT):
        if attempt:
            assert kb.unblock_task(conn, tid)
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
        assert kb.claim_task(conn, tid, claimer="worker") is not None
        assert kb.block_task(conn, tid, reason="which PR?", kind="needs_input")
    assert kb.get_task(conn, tid).status == "triage"
    return tid


def test_triage_sweeps_skip_block_loop_parked_cards(kanban_home):
    """The automatic sweep must not rewrite and re-promote a card the loop breaker
    parked for a human; a card filed into triage for specification still goes."""
    from hermes_cli import kanban_specify as spec

    with kbc.connect() as conn:
        parked = _block_loop_parked_triage(conn)
        fresh = kb.create_task(conn, title="rough idea", triage=True)
        assert {t.id for t in kb.list_tasks(conn, status="triage")} == {parked, fresh}
    assert decomp.list_triage_ids() == [fresh]
    assert spec.list_triage_ids() == [fresh]


def test_operator_can_still_decompose_a_block_loop_parked_card(kanban_home):
    with kbc.connect() as conn:
        parked = _block_loop_parked_triage(conn)
    payload = jsonlib.dumps({"fanout": False, "title": "answered", "body": "go", "assignee": "worker"})
    patches = _patch_list_profiles(["orchestrator", "worker"])
    for p in patches:
        p.start()
    try:
        with _patch_aux_client(payload):
            outcome = decomp.decompose_task(parked, author="ken")
    finally:
        for p in patches:
            p.stop()
    assert outcome.ok, outcome.reason
    with kbc.connect() as conn:
        assert kb.get_task(conn, parked).status != "triage"
