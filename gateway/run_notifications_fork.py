"""Fork-only completion notification helper behind a one-line call in ``run_notifications``."""

from __future__ import annotations

from typing import Any


def handed_off_watcher(session: Any, watcher: dict) -> dict:
    """The parent a subagent handed off to owns the completion, not the identity captured at spawn."""
    if getattr(session, "handoff_note", ""):
        return {**watcher, "parent_session_id": session.parent_session_id, "session_key": session.session_key}
    return watcher
