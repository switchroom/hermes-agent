"""Fork-only: a handed-off process takes the parent's gateway route key, not its physical session id.

``tools/process_registry_handoff.py`` routes the handed process to the parent's ``_gateway_session_key`` and
falls back to ``session_id`` only when there is none. Nous's handoff test gives the parent one id for both, so
it cannot tell the two apart; this case gives them different values (moved out of
tests/tools/test_subagent_process_handoff.py, which is Nous's text again).
"""

import json

from tests.tools import test_subagent_process_handoff as _nous
from tools.process_manage_tool import _handle_process
from terminal_backends.process_registry import process_registry

_plain_spawn = _nous._plain_spawn
clean_queue = _nous.clean_queue


class _GatewayParent:
    def __init__(self):
        self.session_id = "physical-session-handoff"
        self._gateway_session_key = "sess-handoff"
        self._current_task_id = "parent-turn-1"


def test_handoff_routes_to_the_parent_gateway_session_key(clean_queue):
    sid = "sa-0-handoff-route"
    parent = _GatewayParent()
    child = _nous._Child(parent)
    _nous._register(sid, child)
    handed = None
    try:
        handed = process_registry.spawn_local("sleep 30", task_id=sid, owner_task_id=sid)
        out = json.loads(_handle_process(
            {"action": "handoff", "session_id": handed.id, "data": "CI watcher"}, task_id=sid))
        assert out["status"] == "handed_off"
        assert handed.owner_task_id == "parent-turn-1"
        assert handed.session_key == parent._gateway_session_key != parent.session_id
        # Desktop's process.list / process.stop select by spawning session: the parent's, not the gone child's.
        assert handed.parent_session_id == parent.session_id
    finally:
        if handed is not None:
            process_registry.kill_process(handed.id)
        _nous._unregister_subagent(sid)
