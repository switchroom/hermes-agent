"""Fork-only browser config keys, merged into DEFAULT_CONFIG["browser"] at import.

Upstream's `browser` block lives in config_defaults.py exactly as Nous ships it; keep it
there so upstream edits merge cleanly. Add only keys Nous does not have to this overlay.
"""

FORK_BROWSER_DEFAULTS = {"sandbox_required": False}  # fail closed instead of auto-disabling Chromium's sandbox
