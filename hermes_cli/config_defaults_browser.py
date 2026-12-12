"""Fork-only browser config keys, merged into DEFAULT_CONFIG["browser"] at import.

Upstream's `browser` block lives in config_defaults.py exactly as Nous ships it; keep it
there so upstream edits merge cleanly. Add only keys Nous does not have to this overlay.

Other fork-only hermes_cli splits (checked against upstream/main, 12 Dec 2026): the
kanban_db_*.py files move upstream code out of kanban_db.py (block_task, unblock_task,
_route_block live in kanban_db_controls.py; add_comment in kanban_db_comments.py), so
upstream edits to those functions conflict the same way. The rest (kanban_db_guard_wait,
kanban_db_pr_state, kanban_worker_priority, dashboard_auth/log_redaction) are new code.
config_defaults_{auxiliary,voice,env}.py exist upstream and are not fork splits.
"""

FORK_BROWSER_DEFAULTS = {"sandbox_required": False}  # fail closed instead of auto-disabling Chromium's sandbox
