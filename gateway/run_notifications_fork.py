"""Fork-only completion/watch notification helpers behind one-line calls in ``run_notifications``."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

from gateway.session_automation import completion_admission, completion_consumed, producer_identity

logger = logging.getLogger(__name__)


async def local_watch_session_missing(runner: Any, source: Any, evt: dict) -> bool:
    """True when a LOCAL watch notification has no canonical session to enter (orphan producer).

    Canonical local conversations still enter the existing guarded FIFO, even after their last
    viewer detached."""
    from gateway.session_authorities import active_authority
    from gateway.session_persistence import authority_persistence

    authority = active_authority(runner)
    if authority is None or await asyncio.to_thread(
            authority_persistence(authority).sessions.get, source.chat_id) is None:
        logger.debug(
            "Dropping local watch notification with no session authority for session %s",
            evt.get("session_id", "unknown"),
        )
        return True
    return False


async def await_completion_preflights(runner: Any, key: tuple) -> None:
    """Keep a route together until every started preflight has decided its profile policy."""
    while runner._completion_batch_preflights.get(key, 0):
        await runner._completion_batch_preflight_ready.setdefault(key, asyncio.Event()).wait()


async def filter_completion_batch(runner: Any, entries: list) -> tuple[list, list, bool]:
    """Resolve each producer's durable flags in its launch scope.

    Returns ``(entries_to_deliver, native_identities, admitted)``."""
    to_deliver: list = []
    identities: list = []
    native = getattr(runner, "session_authority", None) is not None
    admitted = False
    for item in entries:
        async with runner._completion_event_scope(item[1]):
            if completion_consumed(runner, item[1]):
                continue
            if native:
                if completion_admission(runner, item[1]) is not None:
                    admitted = True
                    continue
                identities.append(producer_identity(runner, item[1]))
            to_deliver.append(item)
    return to_deliver, identities, admitted


async def completion_event_surfaces(runner: Any, evt: dict) -> bool:
    """Filter each event before it can contaminate (or suppress) a foreground batch.

    The shared queue may be drained outside the owning profile's runtime scope."""
    from agent.completion_notices.rendering import should_surface_notification
    from gateway.run_profile_home import completion_event_scope_or_refuse

    scope = await completion_event_scope_or_refuse(runner, evt, "process completion")
    if scope is None:
        return False
    async with scope:
        return bool(should_surface_notification(evt))


@contextlib.asynccontextmanager
async def completion_preflight(runner: Any, route_key: tuple):
    """Count a started preflight on ``route_key`` so the flush waits for it."""
    for attr in ("_completion_batch_preflights", "_completion_batch_preflight_ready"):
        if not hasattr(runner, attr):
            setattr(runner, attr, {})
    runner._completion_batch_preflights[route_key] = runner._completion_batch_preflights.get(route_key, 0) + 1
    try:
        yield
    finally:
        remaining = runner._completion_batch_preflights[route_key] - 1
        if remaining:
            runner._completion_batch_preflights[route_key] = remaining
        else:
            runner._completion_batch_preflights.pop(route_key)
            if ready := runner._completion_batch_preflight_ready.pop(route_key, None):
                ready.set()


def handed_off_watcher(session: Any, watcher: dict) -> dict:
    """The parent a subagent handed off to owns the completion, not the identity captured at spawn."""
    if getattr(session, "handoff_note", ""):
        return {**watcher, "parent_session_id": session.parent_session_id, "session_key": session.session_key}
    return watcher
