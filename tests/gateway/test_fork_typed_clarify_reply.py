"""A message a person types in the app answers the clarify question their chat is waiting on.

Both routes an app uses go through the real ``AuthorityConnection.dispatch``: ``prompt.submit`` (the app
thinks the chat is idle) and ``session.steer`` / ``session.redirect`` (it knows a turn is running)."""
import json
import uuid

import pytest

from approval import clarify_gateway
from tests.gateway.test_prompt_queued_controls import _call, _connection
from tests.gateway.test_session_authority_cancel_settlement import _authority

GENERATION = 1


@pytest.fixture
def waiting(tmp_path, monkeypatch):
    """A session whose running turn is blocked on questions; ``ask`` publishes one, as the turn does."""
    from gateway.config import Platform
    from gateway.session_identity import authenticated_subject
    db, authority = _authority(tmp_path, monkeypatch, platform=Platform.LOCAL)
    authority.sessions['s'].source.chat_id = 's'
    authority.sessions['s'].source.user_id = authenticated_subject({'user_id': 'human'})
    monkeypatch.setattr(authority, '_schedule', lambda ref: None)
    authority.executing['s'] = GENERATION
    key = uuid.uuid4().hex

    def ask(choices=('blue', 'green'), multi_select=False):
        entry = clarify_gateway.register(uuid.uuid4().hex[:10], key, 'Pick a colour',
                                         list(choices) if choices else None, multi_select)
        authority.sessions['s'].controls.register_clarify('s', GENERATION, entry)
        return entry

    with db:
        yield authority, ask
    clarify_gateway.clear_session(key)


def _admitted(authority):
    return [row.request_id for row in authority.persistence.admissions.list(session_id='s', pending_only=False)]


def _consumed(reply, request_id='r1'):
    result = reply.get('result') or {}
    return (result.get('admission_id'), result.get('status')) == (f'clarify:{request_id}', 'terminal')


async def _type(authority, text, request_id='r1', **params):
    return await _call(_connection(authority), 'prompt.submit', text=text, submission_id=request_id, **params)


@pytest.mark.asyncio
@pytest.mark.parametrize('typed, answer', [
    ('green', 'green'), ('1', 'blue'), ('Teal, but only on Fridays', 'Teal, but only on Fridays')])
async def test_a_typed_message_answers_the_open_question_and_starts_no_turn(waiting, typed, answer):
    authority, ask = waiting
    entry = ask()
    reply = await _type(authority, typed)
    assert _consumed(reply), reply
    assert entry.response == answer
    assert _admitted(authority) == []
    assert authority.sessions['s'].controls.snapshot('s', GENERATION) == (), 'viewers drop the card at once'


@pytest.mark.asyncio
async def test_each_message_answers_only_the_question_on_screen_and_a_retry_answers_nothing_more(waiting):
    authority, ask = waiting
    first = ask()
    assert _consumed(await _type(authority, 'green', 'r1'))
    second = ask(choices=('x', 'y'))
    assert _consumed(await _type(authority, 'green', 'r1')), 'retry of the same send'
    assert (first.response, second.response, _admitted(authority)) == ('green', None, [])
    await _type(authority, 'neither', 'r2')
    assert second.response == 'neither'


@pytest.mark.asyncio
async def test_a_retry_of_a_message_already_admitted_never_answers_a_later_question(waiting):
    authority, ask = waiting
    assert (await _type(authority, 'earlier note'))['result']['status'] == 'queued'
    entry = ask()
    await _type(authority, 'earlier note')
    assert entry.response is None
    assert _admitted(authority) == ['r1']


@pytest.mark.asyncio
@pytest.mark.parametrize('text, params', [
    ('/status', {}), ('  /new', {}), ('done: job 4 finished', {'display_kind': 'hidden'}),
    ('later please', {'queued': True}), ('from a script', {'unattended': True}),
    ('from a one-shot', {'finite': True}), ('from a teammate', {'turn_author': 'Marko'}),
])
async def test_commands_and_automatic_messages_leave_the_question_open(waiting, text, params):
    authority, ask = waiting
    entry = ask()
    await _type(authority, text, **params)
    assert entry.response is None


@pytest.mark.asyncio
async def test_a_message_with_staged_images_is_sent_as_before(waiting):
    authority, ask = waiting
    entry = ask()
    conn = _connection(authority)
    conn.staged_images['s'] = ['/nowhere/picture.png']
    await _call(conn, 'prompt.submit', text='look', submission_id='r1')
    assert entry.response is None


@pytest.mark.asyncio
async def test_a_producer_admission_never_answers(waiting):
    """Task notices, cron and other agents enter through ``authority.submit``, not a viewer's verb."""
    from gateway.session_contract import Submission
    from gateway.session_contract import SessionRef
    authority, ask = waiting
    entry = ask()
    await authority.submit(_connection(authority).actor, Submission(
        request_id='notice', ref=SessionRef(authority.profile_id, 's'),
        payload={'text': 'background process finished'}, intent='queue'))
    assert entry.response is None


@pytest.mark.asyncio
async def test_a_stranger_cannot_answer_by_typing(waiting):
    authority, ask = waiting
    entry = ask()
    conn = _connection(authority)
    conn.subscriptions.pop('s')
    reply = await _call(conn, 'prompt.submit', text='green', submission_id='r1')
    assert reply['error']['data']['reason'] == 'permission_denied', reply
    assert entry.response is None


@pytest.mark.asyncio
@pytest.mark.parametrize('method, status', [('session.steer', 'queued'), ('session.redirect', 'redirected')])
async def test_a_mid_turn_correction_answers_the_open_question(waiting, method, status):
    authority, ask = waiting
    entry = ask()
    reply = await _call(_connection(authority), method, text='purple', execution_generation=GENERATION)
    assert reply['result']['status'] == status, reply
    assert entry.response == 'purple'


@pytest.mark.asyncio
async def test_a_multi_select_reply_maps_to_choices_or_passes_through(waiting):
    authority, ask = waiting
    entry = ask(multi_select=True)
    await _type(authority, '1,2', 'r1')
    assert json.loads(entry.response) == ['blue', 'green']
    other = ask(multi_select=True)
    await _type(authority, 'neither of those', 'r2')
    assert other.response == 'neither of those'
