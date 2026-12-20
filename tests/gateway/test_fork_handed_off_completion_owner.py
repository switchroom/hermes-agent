"""A handed-off process's completion goes to the parent it was handed to.

The watcher was armed with the subagent's identity. After ``process(action="handoff")`` the registry
session names the parent, and the completion event must follow the session, or the notice is
addressed to a subagent that has already finished.
"""

from gateway.run import GatewayRunner
from terminal_backends.process_registry import ProcessSession

_WATCHER = {
    "session_id": "proc_handed", "platform": "telegram", "chat_type": "dm", "chat_id": "123",
    "session_key": "agent:main:telegram:dm:child-route", "parent_session_id": "child-session",
}


def _process(**fields):
    session = ProcessSession(id="proc_handed", command="build", started_at=1.0, output_buffer="READY\n",
                             session_key="agent:main:telegram:dm:123", parent_session_id="parent-session",
                             **fields)
    session.exit_code = 0
    return session


def test_handed_off_completion_names_the_parent():
    event = GatewayRunner._build_process_completion_event(_WATCHER, _process(handoff_note="finish build"),
                                                          "proc_handed")
    assert event["parent_session_id"] == "parent-session"
    assert event["session_key"] == "agent:main:telegram:dm:123"
    assert (event["platform"], event["chat_id"]) == ("telegram", "123")


def test_a_process_never_handed_off_keeps_the_watcher_identity():
    event = GatewayRunner._build_process_completion_event(_WATCHER, _process(), "proc_handed")
    assert event["parent_session_id"] == "child-session"
    assert event["session_key"] == "agent:main:telegram:dm:child-route"
