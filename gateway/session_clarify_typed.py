"""A message a person types in an app answers the question their chat is waiting on.

The messaging path does this in ``gateway.run_inbound._hm_clarify_reply``. Apps send text through
``prompt.submit`` (the client thinks the chat is idle, e.g. its card was lost on a reconnect) or
``session.steer`` / ``session.redirect`` (it knows a turn is running), and without this the text waits
behind the question until ``clarify_timeout`` (NousResearch/hermes-agent#145101). Only those viewer
verbs call here: task notices, cron, plugins and other agents enter through ``authority.submit``.
"""
from collections import OrderedDict

from approval import clarify_gateway
from persistence.core.errors import AuthorityRefusal

# ``prompt.submit`` params a person's own composer sends. Anything else (queued for a later turn,
# hidden or machine-authored, attachments, a reply quote, an interrupt request) keeps its old route.
_TYPED_PARAMS = frozenset({
    'session_id', 'profile', 'text', 'submission_id', 'input_id', 'surface', 'title_preview',
    'voice_context', 'voice_turn', 'voice_aside', 'hud_origin', 'interrupted', 'observe_computer'})
_REMEMBERED = 256
_RECEIPT_PREFIX = 'clarify:'  # owner admission ids are bare hex


def answered_question(receipt) -> bool:
    """Whether this ``prompt.submit`` receipt is for text that answered a question: nothing was admitted."""
    return str((receipt or {}).get('admission_id') or '').startswith(_RECEIPT_PREFIX)


def is_typed_submit(params) -> bool:
    return not {key for key, value in params.items() if value not in (None, False, [])} - _TYPED_PARAMS


def _may_answer(connection, ref, text) -> bool:
    if not isinstance(text, str) or not text.strip() or text.lstrip().startswith('/'):
        return False
    if ref.session_id not in connection.subscriptions:
        return False
    try:
        connection.authority.authorize(connection.actor, ref, 'session:respond')
    except AuthorityRefusal:
        return False
    return True


def answer_waiting(connection, ref, generation, text) -> bool:
    """Resolve the oldest question *generation* is showing viewers with *text*; False when none is."""
    authority = connection.authority
    live = authority.sessions.get(ref.session_id)
    if live is None or generation is None:
        return False
    controls = live.controls
    for prompt_id, (entry, prompt) in list(controls.pending.items()):
        if (prompt['kind'] != 'clarify' or prompt['execution_generation'] != generation
                or prompt_id in controls.remote_responders or clarify_gateway.get_pending(prompt_id) is not entry):
            continue
        if not _may_answer(connection, ref, text):
            return False
        # An app card always offers "Other", so prose is an answer here; numbers and labels still map.
        if not entry.awaiting_text:
            clarify_gateway.mark_awaiting_text(prompt_id)
        if clarify_gateway.attempt_text_response(prompt_id, text) != clarify_gateway.TEXT_RESOLVED:
            return False
        controls.snapshot(ref.session_id, generation)  # publishes ``clarify.settled`` now
        return True
    return False


def _receipt(connection, ref, request_id) -> dict:
    """An admission that is already over, so app clients settle the send on it. No admission row or turn
    frame exists for it: a client that would wait for one checks ``answered_question``."""
    return {'admission_id': f'{_RECEIPT_PREFIX}{request_id}', 'ref': {'profile_id': ref.profile_id, 'session_id': ref.session_id},
            'sequence': 0, 'status': 'terminal', 'outcome': 'completed', 'authority_epoch': connection.authority.epoch,
            'execution_generation': None}


async def answer_submit(connection, ref, request_id, text) -> dict | None:
    """``prompt.submit``: the receipt when this send answered a question, now or on its first delivery."""
    authority = connection.authority
    answered = authority.__dict__.setdefault('_typed_clarify_answers', OrderedDict())
    key = (connection.actor.subject, ref.profile_id, ref.session_id, request_id)
    if key in answered:
        retried = answered[key] == text and ref.session_id in connection.subscriptions
        return _receipt(connection, ref, request_id) if retried else None
    live = authority.sessions.get(ref.session_id)
    if live is None or not live.controls.pending:
        return None
    # A retry of a message already admitted as a turn stays that admission.
    from gateway.session_authority import authority_persistence
    if await authority_persistence(authority).aio.admissions.find(
            principal_id=connection.actor.subject, session_id=ref.session_id, request_id=request_id) is not None:
        return None
    if key in answered:  # a concurrent delivery of this send answered during the read
        return _receipt(connection, ref, request_id) if answered[key] == text else None
    if not answer_waiting(connection, ref, authority.executing.get(ref.session_id), text):
        return None
    answered[key] = text
    while len(answered) > _REMEMBERED:
        answered.popitem(last=False)
    return _receipt(connection, ref, request_id)
