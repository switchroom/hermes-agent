"""The delivery state of one human checkpoint: every begun attempt counts until it is settled."""
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_checkpoint_sends as sends
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as kbn

CHAT = dict(platform="slack", chat_id="C1", thread_id="T1")


@pytest.fixture
def checkpoint(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "board.db"))
    kb.init_db()
    conn = kbc.connect()
    task_id = kb.create_task(conn, title="Checkpoint delivery state")
    kbn.add_notify_sub(conn, task_id=task_id, **CHAT)
    kb.add_comment(conn, task_id, "worker", "update", human_checkpoint=True, request_id="cp-1")
    yield conn, dict(task_id=task_id, **CHAT, event_id=kb.list_events(conn, task_id)[-1].id)
    conn.close()


def _witnesses(conn, key):
    return kbn.list_notify_subs(conn, key["task_id"])[0]["checkpoint_pending_event_ids"]


def test_send_the_transport_never_saw_takes_back_only_its_own_attempt(checkpoint):
    conn, key = checkpoint
    assert sends.begin_checkpoint_send(conn, **key).attempt == 1  # Left uncertain.
    for _ in range(5):  # A local session with no viewer refuses every pass, before any transport.
        assert sends.begin_checkpoint_send(conn, **key).attempt == 2
        sends.settle_checkpoint_send(conn, **key, delivered=False)
    assert _witnesses(conn, key) == [key["event_id"]]


def test_attempts_are_bounded_and_an_abandoned_send_is_never_begun_again(checkpoint):
    conn, key = checkpoint
    attempts = [sends.begin_checkpoint_send(conn, **key).attempt for _ in range(sends.MAX_SEND_ATTEMPTS)]
    assert attempts == list(range(1, sends.MAX_SEND_ATTEMPTS + 1))

    over = sends.begin_checkpoint_send(conn, **key)
    assert over.attempt == 0
    assert (over.abandoned.task_id, over.abandoned.event_id, over.abandoned.attempts, over.abandoned.reason) == (
        key["task_id"], key["event_id"], sends.MAX_SEND_ATTEMPTS, "attempts")
    assert _witnesses(conn, key) == []
    assert sends.begin_checkpoint_send(conn, **key) == sends.SendDecision(0)


def test_delivery_clears_every_witness_and_is_never_repeated(checkpoint):
    conn, key = checkpoint
    assert sends.begin_checkpoint_send(conn, **key).attempt == 1
    assert sends.begin_checkpoint_send(conn, **key).attempt == 2
    sends.settle_checkpoint_send(conn, **key, delivered=True)
    assert _witnesses(conn, key) == []
    assert sends.begin_checkpoint_send(conn, **key) == sends.SendDecision(0)
