"""Synthetic-event metadata for watch/completion notifications (moved out of ``run_notifications``)."""
from __future__ import annotations

from typing import Any

from gateway.config import Platform
from gateway.run_notifications_ownership import _local_completion_card


def _watch_notification_metadata(evt: dict, source) -> dict[str, Any]:
    """Synthetic-event metadata for a watch/completion notification: routing pins, proof ids,
    automation identities, and the local async-result card."""
    metadata: dict[str, Any] = {"notification_origin": "process_registry_synthetic"}
    session_key = str(evt.get("session_key") or "").strip()
    from agent.notification_presentation import diagnostic_process_event
    if diagnostic_process_event(evt):
        metadata["notification_category"] = "diagnostic"
    if session_key.startswith("agent:"):
        metadata["gateway_session_key"] = session_key
    parent_session_id = str(evt.get("parent_session_id") or "").strip()
    if parent_session_id:
        metadata["gateway_session_id"] = parent_session_id
    if evt.get('_automation_identities'):
        metadata['automation_identities'] = evt['_automation_identities']
    if source.platform == Platform.LOCAL:
        # A local completion persists as the async-result card the in-process TUI wrote, and a tick
        # carries its CLI receipt; messaging rows stay internal_notification, as on main.
        metadata.update(_local_completion_card(evt))
        from agent.completion_notices.rendering import completion_resumes_parent, delegation_wakes_parent
        if delegation_wakes_parent(evt):
            metadata["completion_wakes_parent"] = True
        if completion_resumes_parent(evt) and "notification_category" not in metadata:
            metadata["completion_resumes_parent"] = True
    proven_session_id = str(evt.get("proven_session_id") or "").strip()
    if proven_session_id:
        metadata["gateway_proven_session_id"] = proven_session_id
    requester_user_id = str(evt.get("user_id") or "").strip()
    if requester_user_id:
        metadata["requester_user_id"] = requester_user_id
    if completion_ids := evt.get("completion_ids"):
        metadata["gateway_completion_ids"] = list(completion_ids)
    return metadata
