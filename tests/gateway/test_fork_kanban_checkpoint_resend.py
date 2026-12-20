"""Human checkpoints reach a chat at least once, and only a bounded number of times.

A checkpoint send that was begun and never settled (the gateway stopped mid-send, or the transport
raised) used to be skipped for good, with nothing saying so. Every test drives the real notifier
pass (collect, then deliver) against a real board.
"""
import asyncio
import logging
import sqlite3
import time

import pytest

from gateway.config import Platform
from gateway.kanban_watchers_notifier import TERMINAL_KINDS
from gateway.run import GatewayRunner
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_checkpoint_sends as sends
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as kbn

BODY = "**Stage one is live**\n**Next:** stage two."
CHAT = dict(platform="telegram", chat_id="42")


class Chat:
    """A push chat. Its first *failing* sends land and then lose their response."""

    def __init__(self, failing=0):
        self.received = []
        self.failing = failing

    async def send(self, chat_id, text, metadata=None):
        self.received.append(text)
        if len(self.received) <= self.failing:
            raise ConnectionError("response lost after remote apply")


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "board.db"))
    kb.init_db()


def _runner(chat):
    runner = GatewayRunner.__new__(GatewayRunner)
    runner.adapters = {Platform.TELEGRAM: chat}
    runner._kanban_sub_fail_counts = {}
    runner._kanban_dispatcher_lock_handle = object()
    return runner


def _notifier_pass(monkeypatch, runner):
    real_sleep = asyncio.sleep

    async def one_pass_then_stop(delay):
        if delay == 5:
            return
        runner._running = False
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", one_pass_then_stop)
    runner._running = True
    asyncio.run(runner._kanban_notifier_watcher(interval=1))


def _checkpoint(request_id="cp-1"):
    with kbc.connect_closing() as conn:
        task_id = kb.create_task(conn, title="Cutover " + request_id)
        kbn.add_notify_sub(conn, task_id=task_id, **CHAT)
        kb.add_comment(conn, task_id, "worker", BODY, human_checkpoint=True, request_id=request_id)
        return task_id, kb.list_events(conn, task_id)[-1].id


def _stop_gateway_mid_send(task_id, event_id):
    """Leave what a gateway that stopped between claim and settle leaves: cursor past, send begun."""
    with kbc.connect_closing() as conn:
        kbn.claim_unseen_events_for_sub(conn, task_id=task_id, **CHAT, kinds=TERMINAL_KINDS)
        assert sends.begin_checkpoint_send(conn, task_id=task_id, **CHAT, event_id=event_id).attempt == 1


def _written_ago(event_id, seconds):
    with kbc.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE task_events SET created_at = ? WHERE id = ?", (int(time.time()) - seconds, event_id))


def _sub(task_id):
    with kbc.connect_closing() as conn:
        return kbn.list_notify_subs(conn, task_id)[0]


def _warnings(caplog, needle):
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and needle in r.getMessage()]


def test_send_cut_off_by_a_restart_is_made_again_on_the_next_pass(board, monkeypatch):
    task_id, event_id = _checkpoint()
    _stop_gateway_mid_send(task_id, event_id)
    chat = Chat()
    runner = _runner(chat)

    _notifier_pass(monkeypatch, runner)
    assert chat.received == [BODY]
    sub = _sub(task_id)
    assert sub["checkpoint_pending_event_ids"] == [] and sub["last_ping_event_id"] == event_id

    _notifier_pass(monkeypatch, runner)
    assert chat.received == [BODY]


def test_lost_response_is_resent_once_the_transport_recovers(board, monkeypatch):
    task_id, event_id = _checkpoint()
    chat = Chat(failing=1)
    runner = _runner(chat)

    _notifier_pass(monkeypatch, runner)
    assert chat.received == [BODY] and _sub(task_id)["checkpoint_pending_event_ids"] == [event_id]
    _notifier_pass(monkeypatch, runner)
    _notifier_pass(monkeypatch, runner)

    assert chat.received == [BODY, BODY]  # A possible duplicate, never a silent drop.
    sub = _sub(task_id)
    assert sub["checkpoint_pending_event_ids"] == [] and sub["last_ping_event_id"] == event_id


def test_send_that_keeps_failing_stops_at_the_bound_and_says_so(board, monkeypatch, caplog):
    task_id, _event_id = _checkpoint()
    chat = Chat(failing=sends.MAX_SEND_ATTEMPTS + 5)
    runner = _runner(chat)

    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        for _ in range(sends.MAX_SEND_ATTEMPTS + 3):
            _notifier_pass(monkeypatch, runner)

    assert len(chat.received) == sends.MAX_SEND_ATTEMPTS
    abandoned = _warnings(caplog, "abandoned an uncertain checkpoint send")
    assert len(abandoned) == 1 and task_id in abandoned[0] and "old" in abandoned[0]
    assert _sub(task_id)["checkpoint_pending_event_ids"] == []

    # The subscription is not wedged behind the abandoned checkpoint: later work still reports.
    chat.failing = 0
    with kbc.connect_closing() as conn:
        kb.complete_task(conn, task_id, summary="cutover finished")
    _notifier_pass(monkeypatch, runner)
    assert len(chat.received) == sends.MAX_SEND_ATTEMPTS + 1 and chat.received[-1] != BODY


@pytest.mark.parametrize("hours_old,resent", [(23, True), (25, False)])
def test_uncertain_send_is_made_again_only_inside_the_resend_window(board, monkeypatch, hours_old, resent):
    task_id, event_id = _checkpoint()
    _stop_gateway_mid_send(task_id, event_id)
    _written_ago(event_id, hours_old * 3600)
    chat = Chat()

    _notifier_pass(monkeypatch, _runner(chat))

    assert chat.received == ([BODY] if resent else [])
    assert _sub(task_id)["checkpoint_pending_event_ids"] == []


def test_old_backlog_is_abandoned_in_one_line_and_nothing_is_sent(board, monkeypatch, caplog):
    stuck = [_checkpoint(f"cp-{n}") for n in range(4)]
    for task_id, event_id in stuck:
        _stop_gateway_mid_send(task_id, event_id)
        _written_ago(event_id, 30 * 86400)
    # The live backlog: later events of the same task were delivered past the stuck checkpoint.
    with kbc.connect_closing() as conn, kb.write_txn(conn):
        conn.execute("UPDATE kanban_notify_subs SET last_ping_event_id = last_event_id + 50, "
                     "last_event_id = last_event_id + 50 WHERE task_id = ?", (stuck[0][0],))
    chat = Chat()
    runner = _runner(chat)

    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        _notifier_pass(monkeypatch, runner)
        _notifier_pass(monkeypatch, runner)

    assert chat.received == []
    assert all(_sub(task_id)["checkpoint_pending_event_ids"] == [] for task_id, _ in stuck)
    summary = _warnings(caplog, "uncertain checkpoint send")
    assert len(summary) == 1 and "abandoned 4 " in summary[0] and "without resending" in summary[0]

    # A new checkpoint on a task of the cleared backlog is delivered as usual.
    with kbc.connect_closing() as conn:
        kb.add_comment(conn, stuck[1][0], "worker", "fresh update", human_checkpoint=True, request_id="cp-new")
    _notifier_pass(monkeypatch, runner)
    assert chat.received == ["fresh update"]


def _settle_fails(monkeypatch, times):
    """The board refuses the first *times* writes that record a checkpoint as sent."""
    real_settle, calls = sends.settle_checkpoint_send, []

    def settle(conn, **kwargs):
        calls.append(kwargs["task_id"])
        if len(calls) <= times:
            raise sqlite3.OperationalError("database is locked")
        return real_settle(conn, **kwargs)

    monkeypatch.setattr(sends, "settle_checkpoint_send", settle)
    return calls


def test_failed_record_of_a_sent_checkpoint_costs_one_duplicate_and_nothing_else(board, monkeypatch, caplog):
    tasks = [_checkpoint(f"cp-{n}") for n in range(2)]
    with kbc.connect_closing() as conn:
        for task_id, _event_id in tasks:
            kb.complete_task(conn, task_id, summary="cutover finished")
    chat = Chat()
    runner = _runner(chat)
    refused = _settle_fails(monkeypatch, times=1)

    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        _notifier_pass(monkeypatch, runner)

    # The pass went on past the failed write: the other task's checkpoint and completion are out.
    other = next(task_id for task_id, _ in tasks if task_id != refused[0])
    assert chat.received.count(BODY) == 2
    assert [other in text for text in chat.received if text != BODY] == [True]
    assert len(_warnings(caplog, "checkpoint send uncertain")) == 1

    for _ in range(3):
        _notifier_pass(monkeypatch, runner)

    # The unrecorded checkpoint went out once more, with the completion held back behind it.
    assert chat.received.count(BODY) == 3
    completions = [text for text in chat.received if text != BODY]
    assert len(completions) == 2 and all(any(task_id in text for text in completions) for task_id, _ in tasks)
    for task_id, event_id in tasks:
        sub = _sub(task_id)
        assert sub["checkpoint_pending_event_ids"] == [] and sub["last_ping_event_id"] > event_id


def test_record_that_keeps_failing_stops_at_the_bound(board, monkeypatch, caplog):
    task_id, _event_id = _checkpoint()
    chat = Chat()
    runner = _runner(chat)
    _settle_fails(monkeypatch, times=10**6)

    with caplog.at_level(logging.WARNING, logger="gateway.run"):
        for _ in range(sends.MAX_SEND_ATTEMPTS + 3):
            _notifier_pass(monkeypatch, runner)

    assert chat.received == [BODY] * sends.MAX_SEND_ATTEMPTS
    assert len(_warnings(caplog, "abandoned an uncertain checkpoint send")) == 1
    assert _sub(task_id)["checkpoint_pending_event_ids"] == []
