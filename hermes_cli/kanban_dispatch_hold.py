"""Kanban dispatch hold: stop starting new cards on this Hermes home without stopping anything else.

``hermes pause`` (the emergency stop) pauses cron, Kanban and new chat turns together. A restart
that waits for the agent to go idle needs something narrower: its Kanban board must stop
claiming new cards so the running ones can finish, while chat keeps working. A hold is a JSON
sentinel at ``<kanban home>/kanban/DISPATCH_HOLD`` covering every board of that home::

    {"reason": "...", "holder": "...", "engaged_at": "<iso>", "expires_at": "<iso>" | null}

While it is engaged the dispatcher still runs every tick's reclaim and promotion (a crashed
worker is still released, so the board can drain), but spawns nothing. Running workers are never
touched. ``expires_at`` bounds a hold whose owner died: past it the hold is lapsed and ignored.
An unreadable or malformed sentinel still counts as engaged (fail safe), with no expiry, and is
reported as such so a person can release it.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Optional

SENTINEL_NAME = "DISPATCH_HOLD"
MAX_REASON_CHARS = 300
MAX_HOLDER_CHARS = 120


def sentinel_path() -> Path:
    """``<kanban home>/kanban/DISPATCH_HOLD``, beside the dispatcher's singleton lock."""
    from hermes_cli import kanban_db as kb

    return kb.kanban_home() / "kanban" / SENTINEL_NAME


def _parse_time(value) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _now(now: Optional[datetime]) -> datetime:
    return now if now is not None else datetime.now(UTC)


def read_hold(now: Optional[datetime] = None) -> Optional[dict]:
    """The engaged hold, or ``None`` when there is none or it has lapsed.

    The result always carries ``reason``, ``holder``, ``engaged_at``, ``expires_at`` (strings or
    ``None``) and ``readable`` (``False`` for a sentinel that exists but cannot be parsed).
    """
    path = sentinel_path()
    try:
        raw = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return None
    except OSError:
        return {"reason": None, "holder": None, "engaged_at": None, "expires_at": None, "readable": False}
    try:
        body = json.loads(raw)
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return {"reason": None, "holder": None, "engaged_at": None, "expires_at": None, "readable": False}
    expires = _parse_time(body.get("expires_at"))
    if body.get("expires_at") not in (None, "") and expires is None:
        # A present but unparseable expiry must not make the hold permanent by accident, nor
        # silently lapse it: report it unreadable, which still holds (fail safe).
        return {"reason": _text(body.get("reason"), MAX_REASON_CHARS), "holder": _text(body.get("holder"), MAX_HOLDER_CHARS),
                "engaged_at": _text(body.get("engaged_at"), 64), "expires_at": None, "readable": False}
    if expires is not None and _now(now) >= expires:
        return None
    return {
        "reason": _text(body.get("reason"), MAX_REASON_CHARS),
        "holder": _text(body.get("holder"), MAX_HOLDER_CHARS),
        "engaged_at": _text(body.get("engaged_at"), 64),
        "expires_at": expires.isoformat() if expires is not None else None,
        "readable": True,
    }


def is_held(now: Optional[datetime] = None) -> bool:
    return read_hold(now) is not None


def _text(value, limit: int) -> Optional[str]:
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text[:limit] or None


def engage(reason: Optional[str] = None, *, holder: Optional[str] = None, ttl_seconds: Optional[float] = None,
           now: Optional[datetime] = None) -> dict:
    """Create or replace the hold (atomic rename). ``ttl_seconds`` sets ``expires_at``; ``None`` = no expiry."""
    if ttl_seconds is not None and ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be positive")
    at = _now(now)
    body = {
        "reason": _text(reason, MAX_REASON_CHARS),
        "holder": _text(holder, MAX_HOLDER_CHARS),
        "engaged_at": at.isoformat(),
        "expires_at": (at + timedelta(seconds=float(ttl_seconds))).isoformat() if ttl_seconds is not None else None,
    }
    path = sentinel_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{SENTINEL_NAME}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(body, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return {**body, "readable": True}


class HolderMismatch(RuntimeError):
    """``release(holder=...)`` found a hold owned by someone else; nothing was removed."""


def release(*, holder: Optional[str] = None) -> bool:
    """Remove the hold. With ``holder`` set, only a hold engaged by that holder (or a lapsed or
    unreadable one) is removed; another holder's live hold raises :class:`HolderMismatch`.
    Returns whether a sentinel was removed."""
    path = sentinel_path()
    if holder is not None:
        current = read_hold()
        if current is not None and current.get("readable") and current.get("holder") not in (None, _text(holder, MAX_HOLDER_CHARS)):
            raise HolderMismatch(f"the hold belongs to {current.get('holder')!r}")
    try:
        path.unlink()
        return True
    except FileNotFoundError:
        return False


def describe(hold: Optional[dict]) -> str:
    """One line for the board: ``""`` when not held."""
    if hold is None:
        return ""
    if not hold.get("readable"):
        return ("New work is paused: the dispatch hold file is unreadable. "
                "Release it with `hermes kanban hold --release`.")
    parts = ["New work is paused"]
    if hold.get("reason"):
        parts[0] += f": {hold['reason']}"
    extra = []
    if hold.get("holder"):
        extra.append(f"by {hold['holder']}")
    if hold.get("engaged_at"):
        extra.append(f"since {hold['engaged_at']}")
    if hold.get("expires_at"):
        extra.append(f"until {hold['expires_at']} at the latest")
    if extra:
        parts.append(f"({', '.join(extra)})")
    return " ".join(parts) + ". Running cards continue."
