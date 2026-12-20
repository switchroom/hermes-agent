"""Vault page I/O is re-admitted against the Bot Desktop lease on its captured connection.

The lease consulted is always the calling profile's own, exactly as the native
``browser.session`` fence does. Nothing here compares profile homes or refuses for ownership.
"""
from __future__ import annotations

import json

_SESSION_SENTINEL = "_HERMES_BU_LOCAL_SESSION"


def remember_session(env, session_info):
    # Internal routing metadata, consumed before the harness subprocess: the launcher identity
    # tells the vault connection whether it rides a persistent (retained) local browser.
    env[_SESSION_SENTINEL] = json.dumps({
        key: session_info[key] for key in ('launcher_key', 'features') if key in session_info})


def take_session(env, local_engine):
    return json.loads(env.pop(_SESSION_SENTINEL, json.dumps({'features': {'local': bool(local_engine)}})))


def connection_session(session_info, cdp_url):
    """The route a vault connection is bound to: local or not, and whether its browser is persistent."""
    from hermes_constants import hermes_home_key
    from browser import launcher as browser_launcher

    info = {key: session_info[key] for key in ('launcher_key', 'features') if key in session_info}
    info.update(cdp_url=cdp_url, home_key=hermes_home_key())
    if (info.get('features') or {}).get('local'):
        key = info.get('launcher_key')
        browser = browser_launcher.get_browser(key) if key else None
        info['shared_profile'] = browser is not None and not browser.ephemeral
    return info


def run_vault_io(supervisor, task_id, operation):
    """Re-admit page I/O on its captured socket after prompts or connection replacement."""
    from browser.session import session_for_task

    info = getattr(supervisor, "browser_session_info", None)  # a bare test double has none
    if info is None:
        info = session_for_task(task_id)
    return run_fenced(info, operation)


def connect_vault(task_id, info, endpoint, policy, timeout):
    from browser.supervisor import SUPERVISOR_REGISTRY

    def attach():
        return {'supervisor': SUPERVISOR_REGISTRY.get_or_start(
            task_id=task_id, cdp_url=endpoint, dialog_policy=policy, dialog_timeout_s=timeout,
            session_info=connection_session(info, endpoint))}

    return run_fenced(info, attach).get('supervisor')


def evaluate_vault(supervisor, task_id, expression, session_id=None):
    """Evaluate on the captured socket, re-admitted, pinned to the page session the caller checked."""
    result = run_vault_io(supervisor, task_id, lambda: supervisor.evaluate_runtime(
        expression, session_id=session_id, await_promise=False))
    if 'ok' not in result and result.get('code'):  # the fence refused before the evaluate ran
        return {'success': False, 'error_type': result['code'], 'error': result.get('error', '')}
    if result.get('ok'):
        return {'success': True, 'result': result.get('result'), 'document': result.get('document')}
    error = str(result.get('error') or 'evaluate failed')
    moved = 'supervisor' in error.lower() or result.get('code') == 'session_changed'
    return {'success': False, 'error_type': 'supervisor_required' if moved else 'eval_failed', 'error': error}


def run_fenced(session_info, fn):
    """Vault I/O on a local browser is admitted at the write, whether or not a screen is published yet."""
    if not (session_info.get("features") or {}).get("local"):
        return fn()
    from bots.desktop import lease

    try:
        admitted = lease.assert_agent_may_act()
    except lease.HumanHasControl as exc:
        return {"success": False, "error": str(exc), "code": "human_has_control"}
    result = fn()
    if lease.get().epoch != admitted.epoch:
        return {"success": False, "code": "human_has_control",
                "error": "A human took over the bot's screen while this browser command ran; its result was "
                         "discarded. Tell the user what you need; retry once they hand back."}
    return result
