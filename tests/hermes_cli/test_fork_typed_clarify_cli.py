"""Terminal clients end at once when their send answered an open question: no turn follows (HF-1002)."""
import asyncio
import threading

from hermes_cli.gateway_agent import GatewayAgent
from hermes_cli.gateway_chat_view import GatewayChatView
from hermes_cli.gateway_connection import GatewayConnection
from tests.hermes_cli.test_gateway_agent import SID, FakeClient, connect_with

ANSWERED = {"admission_id": "clarify:r", "status": "terminal"}


class Client(FakeClient):
    async def rpc(self, method, *, _timeout=None, **params):
        if method == "prompt.submit":
            self.calls.append((method, params))
            return dict(ANSWERED)
        return await super().rpc(method, _timeout=_timeout, **params)


def test_the_classic_cli_turn_returns_without_waiting_for_a_turn():
    client = Client([])
    conn = GatewayConnection(connect=connect_with(client))
    conn.start(5)
    conn.state(SID)
    try:
        agent = GatewayAgent(connection=conn, session_id=SID)
        printed = []
        agent._print_fn = printed.append
        done = {}
        worker = threading.Thread(target=lambda: done.setdefault("r", agent.run_conversation(
            "green", conversation_history=[])), daemon=True)
        worker.start()
        worker.join(8)
        assert not worker.is_alive(), "run_conversation waited for a turn that was never admitted"
        assert not done["r"]["failed"] and done["r"]["messages"] == []
        assert "prompt.receipt" not in [m for m, _ in client.calls]
        assert printed
    finally:
        conn.close()


def test_the_chat_view_tracks_no_admission_for_an_answer():
    async def run():
        view = GatewayChatView(Client([]), {"stored_session_id": SID})
        await view.submit("green")
        return view.mine

    assert asyncio.run(run()) == {}
