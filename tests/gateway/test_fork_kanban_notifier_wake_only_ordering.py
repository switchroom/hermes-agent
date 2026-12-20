"""Wake-only (delivery_mode='wake') push-adapter delivery ordering.

For a push-adapter subscription in wake-only mode the visible text ping is
intentionally skipped (the ``send_passive`` gate), so the wake injection IS
the sole delivery. The cursor must therefore only advance AFTER the wake
succeeds: advancing first and running the wake best-effort afterwards let a
failed wake permanently lose the event — the exact bug class the non-push
(api_server) self-post branch already guards against with rewind/retry.

Residual insight extracted from closed PR #84191 (@MaximCrabbe).
"""

import asyncio

from gateway.config import Platform
from gateway.run import GatewayRunner
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_notify as kbn


class RecordingAdapter:
    """Push-capable adapter (no supports_async_delivery attr => push)."""

    def __init__(self):
        self.sent = []
        self.handled = []

    async def send(self, chat_id, text, metadata=None):
        self.sent.append({"chat_id": chat_id, "text": text, "metadata": metadata or {}})

    async def handle_message(self, event):
        self.handled.append(event)
        event._gateway_accepted = True


class FailingWakeAdapter(RecordingAdapter):
    """Push adapter whose wake injection (handle_message) always fails."""

    async def handle_message(self, event):
        self.handled.append(event)
        raise RuntimeError("simulated wake failure")


async def _run_one_notifier_tick(monkeypatch, runner):
    real_sleep = asyncio.sleep

    async def fake_sleep(delay):
        if delay == 5:
            return
        runner._running = False
        await real_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    await runner._kanban_notifier_watcher(interval=1)


def _make_runner(adapter):
    runner = GatewayRunner.__new__(GatewayRunner)
    runner._running = True
    runner.adapters = {Platform.TELEGRAM: adapter}
    runner._kanban_sub_fail_counts = {}
    runner._kanban_dispatcher_lock_handle = object()
    return runner


def _make_completed_task(delivery_mode, summary="done"):
    conn = kbc.connect()
    try:
        tid = kb.create_task(
            conn,
            title="wake ordering task",
            assignee="worker",
            session_id="agent:main:telegram:dm:chat-1",
        )
        kbn.add_notify_sub(
            conn,
            task_id=tid,
            platform="telegram",
            chat_id="chat-1",
            chat_type="dm",
            delivery_mode=delivery_mode,
        )
        kb.complete_task(conn, tid, summary=summary)
        return tid
    finally:
        conn.close()


def _unseen_terminal_events(tid):
    conn = kbc.connect()
    try:
        _, events = kbn.unseen_events_for_sub(
            conn,
            task_id=tid,
            platform="telegram",
            chat_id="chat-1",
            kinds=["completed", "blocked", "gave_up", "crashed", "timed_out"],
        )
        return events
    finally:
        conn.close()


def _subs(tid):
    conn = kbc.connect()
    try:
        return kbn.list_notify_subs(conn, tid)
    finally:
        conn.close()










def test_wake_only_completion_still_uploads_artifacts_once(tmp_path, monkeypatch):
    """Wake-only skips the text ping, not the handoff's files: they upload once,
    and a wake retry does not upload them again."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "wake-artifacts.db"))
    kb.init_db()
    tid = _make_completed_task("wake")

    adapter = FailingWakeAdapter()
    runner = _make_runner(adapter)
    uploads = []

    async def record_upload(**kwargs):
        uploads.append(kwargs)

    runner._deliver_kanban_artifacts = record_upload
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert adapter.sent == [], "wake-only mode must not send a text ping"
    assert len(uploads) == 1 and uploads[0]["chat_id"] == "chat-1"
    assert len(_unseen_terminal_events(tid)) == 1, "failed wake is retried"

    runner._running = True
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))
    assert len(adapter.handled) == 2, "wake retried"
    assert len(uploads) == 1, "artifacts must not re-upload on a wake retry"


# --- A busy destination chat changes nothing: the subscription's delivery mode decides ---

_BODY = "The notifier sends the plain notice at once."
_SUMMARY = f"**Delivered**\n{_BODY}\n\n**Evidence**\nPR and CI links.\n\n**Remaining**\nNothing"


def _mark_destination_busy(monkeypatch, runner):
    """Put the wake destination's session key in ``_running_agents`` (a turn is running)."""
    from gateway.session import SessionSource

    key = runner._session_key_for_source(
        SessionSource(platform=Platform.TELEGRAM, chat_id="chat-1", chat_type="dm"))
    assert key
    monkeypatch.setattr(GatewayRunner, "_running_agents", {key: object()}, raising=False)
    return key


def test_notify_wake_busy_destination_gets_notice_now_and_a_plain_wake(tmp_path, monkeypatch):
    """The stock chat default: the plain notice (stock text: the summary's first line) goes out
    at once, whatever the chat is doing, and the wake is queued with the stock prompt."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "notify-wake-busy.db"))
    kb.init_db()
    tid = _make_completed_task("notify+wake", summary=_SUMMARY)

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)
    _mark_destination_busy(monkeypatch, runner)
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert len(adapter.sent) == 1, "the plain notice is sent immediately"
    text = adapter.sent[0]["text"]
    assert tid in text
    assert "**Delivered**" in text
    assert _BODY not in text, "stock notice: the summary's first line, not the text under it"
    assert len(adapter.handled) == 1, "the wake is still delivered (queued behind the turn)"
    assert "already got the plain notice" not in adapter.handled[0].text
    assert _unseen_terminal_events(tid) == []


def test_wake_only_busy_destination_still_sends_no_ping(tmp_path, monkeypatch):
    """An explicit wake-only subscription stays wake-only while its chat is mid-turn: no busy
    probe turns it into a ping, and the wake prompt is not told one was sent."""
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "wake-busy.db"))
    kb.init_db()
    tid = _make_completed_task("wake", summary=_SUMMARY)

    adapter = RecordingAdapter()
    runner = _make_runner(adapter)
    _mark_destination_busy(monkeypatch, runner)
    asyncio.run(_run_one_notifier_tick(monkeypatch, runner))

    assert adapter.sent == [], "wake-only mode must not send a text ping"
    assert len(adapter.handled) == 1
    assert "already got the plain notice" not in adapter.handled[0].text
    assert tid in adapter.handled[0].text


# --- The completed and review notices carry stock text: the task's own title, no plugin link ---

def _stored_link_callback(monkeypatch):
    """A callback stored under the retired ``kanban_task_link`` name, as an older plugin leaves it."""
    from hermes_cli.plugins import get_plugin_manager

    calls = []

    def callback(**kwargs):
        calls.append(kwargs)
        return {"url": "https://tracker.example/team/issue/HF-123/fix", "text": "HF-123 Fix"}

    mgr = get_plugin_manager()
    monkeypatch.setattr(mgr, "_hooks", {**mgr._hooks, "kanban_task_link": [callback]})
    return calls


def test_completed_notice_keeps_the_plain_title_when_a_plugin_offers_a_link(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_DB", str(tmp_path / "plain-title.db"))
    kb.init_db()
    _make_completed_task("notify", summary="shipped")
    calls = _stored_link_callback(monkeypatch)

    adapter = RecordingAdapter()
    asyncio.run(_run_one_notifier_tick(monkeypatch, _make_runner(adapter)))

    assert len(adapter.sent) == 1
    text = adapter.sent[0]["text"]
    assert "wake ordering task" in text and "shipped" in text
    assert "](" not in text, "the title is plain text, not a Markdown link"
    assert calls == [], "the notifier consults no plugin for the notice title"
