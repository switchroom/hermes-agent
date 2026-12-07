"""A review run never takes the card's implementer pin; unpinned implementer runs take kanban.worker_model.

Builder and checker must differ: a card pinned to a cheap model is reviewed on ``kanban.review_model``,
else on the assignee profile's own model."""
from pathlib import Path
from types import SimpleNamespace

import pytest

PROFILE = {"model": {"provider": "anthropic", "default": "profile-model"}}


def _card(**kw):
    return SimpleNamespace(**{"id": "t_x", "assignee": "worker", "model_override": None, "provider_override": None,
                              "reasoning_effort": None, **kw})


def _policy(card, kanban=None, review=False):
    from gateway.session_kanban import kanban_launch_policy
    config = dict(PROFILE, **({"kanban": kanban} if kanban is not None else {}))
    return kanban_launch_policy(card, str(Path(__file__).parent), config, review=review)


PINNED = dict(model_override="sonnet", provider_override="claude-sub", reasoning_effort="low")


def test_pinned_implementer_runs_the_pin_even_with_worker_model_set():
    policy = _policy(_card(**PINNED), {"worker_model": "other", "worker_provider": "x", "review_model": "opus"})
    assert (policy.model, policy.provider) == ("sonnet", "claude-sub")


def test_pinned_review_uses_review_model_when_set():
    policy = _policy(_card(**PINNED), {"review_model": "opus", "review_provider": "anthropic"}, review=True)
    assert (policy.model, policy.provider) == ("opus", "anthropic")


def test_pinned_review_without_review_model_uses_the_profile_model():
    for kanban in (None, {}, {"review_model": "", "review_provider": "anthropic"}, {"review_model": "  "}):
        policy = _policy(_card(**PINNED), kanban, review=True)
        assert policy.model == "profile-model" and policy.provider != "claude-sub"


def test_review_run_drops_the_implementers_reasoning_level():
    pinned = _policy(_card(**PINNED), review=False)
    reviewed = _policy(_card(**PINNED), review=True)
    assert pinned.config()['agent']['reasoning_effort'] == 'low'
    assert reviewed.config().get('agent', {}).get('reasoning_effort') != 'low'


def test_unpinned_card_is_unchanged_without_config():
    assert _policy(_card()).model == "profile-model"
    assert _policy(_card(), review=True).model == "profile-model"


def test_unpinned_implementer_uses_worker_model_and_unpinned_review_does_not():
    kanban = {"worker_model": "sonnet", "worker_provider": "claude-sub"}
    implementer = _policy(_card(), kanban)
    assert (implementer.model, implementer.provider) == ("sonnet", "claude-sub")
    assert _policy(_card(), kanban, review=True).model == "profile-model"


def test_a_provider_never_comes_without_a_model():
    from hermes_cli.kanban_worker_preflight import run_pin
    assert run_pin(_card(), {"kanban": {"worker_provider": "p", "review_provider": "p"}}, False) == (None, None)
    assert run_pin(_card(), {"kanban": {"worker_provider": "p", "review_provider": "p"}}, True) == (None, None)


def test_the_claim_lane_marks_a_review_run(tmp_path, monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_connect import connect_closing
    from hermes_cli.kanban_worker_preflight import is_review_run

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(tmp_path))
    monkeypatch.delenv("HERMES_KANBAN_DB", raising=False)
    kb.create_board("work")
    with connect_closing(board="work") as conn:
        task_id = kb.create_task(conn, title="t", assignee="worker", board="work", model_override="sonnet")
        kb.recompute_ready(conn)
        impl = kb.claim_task(conn, task_id)
        assert is_review_run(impl, "work") is False
        conn.execute("UPDATE tasks SET status='review', claim_lock=NULL, current_run_id=NULL WHERE id=?", (task_id,))
        conn.commit()
        review = kb.claim_review_task(conn, task_id)
        assert review.model_override == "sonnet"  # the pin is still on the card ...
        assert is_review_run(review, "work") is True  # ... but this run is a review run
