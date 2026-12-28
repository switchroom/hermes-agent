"""An ACP editor prompt that answers an open question ends cleanly, and its ``/queue`` never answers (HF-1002)."""
import asyncio
import uuid

import acp
import pytest

from approval import clarify_gateway
from tests.acp_adapter import test_retained_identity_retirement as base
from tests.acp_adapter.test_retained_identity_retirement import _acp, _settled

pytestmark = pytest.mark.usefixtures('authority_cwd_in_tmp')

owner = base.owner  # the shared real-authority fixture


@pytest.mark.asyncio
@pytest.mark.parametrize('typed, answer', [('green', 'green'), ('/queue green', None)])
async def test_an_editor_prompt_while_a_question_is_open(owner, typed, answer):
    agent = await _acp(owner)
    key = uuid.uuid4().hex
    try:
        owner.authority.executing[owner.sid] = 1
        entry = clarify_gateway.register(uuid.uuid4().hex[:10], key, 'Pick', ['blue', 'green'])
        owner.authority.sessions[owner.sid].controls.register_clarify(owner.sid, 1, entry)
        sent = asyncio.create_task(agent.prompt([acp.text_block(typed)], owner.sid))
        if answer is None:
            await _settled(owner, 1)
            assert entry.response is None
        response = await asyncio.wait_for(sent, 5)
        assert response.stop_reason == 'end_turn'
        assert entry.response == answer
    finally:
        clarify_gateway.clear_session(key)
        agent._event_task.cancel()
