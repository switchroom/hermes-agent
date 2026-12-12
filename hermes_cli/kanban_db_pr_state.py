"""Whether a PR the ``active_pr`` respawn guard waits on is still open.

The guard holds a card while a recent comment links a GitHub PR, so a respawn
cannot open a duplicate. A comment cannot say when that PR merges, so the card
used to park as "waiting for PR #N to merge" long after the merge. The guard now
asks GitHub, and lifts once every PR it saw is closed (merged or not). It also reports when
the PR's exact-head CI finished (every check run on the current head completed), which wakes the
PR's owner once (``kanban_db_guard_wait.ci_finish_unspent``).

Fail closed: an unreachable API, a private repo without a token or a rate limit
answers "unknown", which keeps the guard. Answers are cached per process for
``_TTL_SECONDS`` because the dispatcher re-checks every tick and an anonymous
caller shares 60 requests an hour with everything behind the same IP.
"""
from __future__ import annotations

import datetime
import json
import logging
import re
import threading
import time
import urllib.error
import urllib.request
from typing import Iterable, Optional

logger = logging.getLogger(__name__)

_PR_URL_RE = re.compile(r"github\.com/([^/\s]+)/([^/\s]+)/pull/(\d+)", re.IGNORECASE)
_API_URL = "https://api.github.com/repos/{owner}/{repo}/pulls/{number}"
_TIMEOUT_SECONDS = 5
_TTL_SECONDS = 300
_TOKEN_REFUSED = frozenset({401, 403, 404})

_cache: dict[tuple[str, str, int], tuple[float, Optional[bool]]] = {}
_ci_cache: dict[tuple[str, str, int], tuple[float, Optional[int]]] = {}
_cache_lock = threading.Lock()


def _get_json(url: str, what: str):
    """GET one GitHub API document, or None when it cannot be read.

    A token the repo's owner refuses (an org that forbids long-lived fine-grained
    tokens answers 403, one the token cannot see 404) is asked again anonymously:
    a public repo still answers, so its merged PR stops holding the card (HF-740)."""
    from hermes_cli.github_api import github_token

    for token in dict.fromkeys((github_token(), None)):
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "hermes-kanban-respawn-guard"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers),
                                        timeout=_TIMEOUT_SECONDS) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            logger.debug("kanban respawn guard: %s state unknown: %s", what, exc)
            if not token or exc.code not in _TOKEN_REFUSED:
                return None
        except (OSError, ValueError) as exc:  # URLError/timeouts are OSError
            logger.debug("kanban respawn guard: %s state unknown: %s", what, exc)
            return None
    return None


def fetch_pr_closed(owner: str, repo: str, number: int) -> Optional[bool]:
    """GitHub's answer: True closed (merged or not), False open, None unknown."""
    data = _get_json(_API_URL.format(owner=owner, repo=repo, number=number), f"PR {owner}/{repo}#{number}")
    state = data.get("state") if isinstance(data, dict) else None
    return True if state == "closed" else False if state == "open" else None


def fetch_ci_finished_at(owner: str, repo: str, number: int) -> Optional[int]:
    """Epoch second the exact head commit's CI finished, success or failure.

    None while any check run on the PR's CURRENT head is unfinished, when the head has no
    check runs, or when GitHub cannot say (fail closed: the card stays held). A push moves
    the head, so an older head's results never count."""
    pr = _get_json(_API_URL.format(owner=owner, repo=repo, number=number), f"PR {owner}/{repo}#{number}")
    head = pr.get("head") if isinstance(pr, dict) else None
    sha = head.get("sha") if isinstance(head, dict) else None
    if not isinstance(sha, str) or not sha:
        return None
    checks_url = _API_URL.replace("/pulls/{number}", "/commits/{sha}/check-runs?per_page=100")
    data = _get_json(checks_url.format(owner=owner, repo=repo, sha=sha), f"CI {owner}/{repo}@{sha[:10]}")
    runs = data.get("check_runs") if isinstance(data, dict) else None
    if not isinstance(runs, list) or not runs or data.get("total_count") != len(runs):
        return None  # none yet, or more than one page: cannot prove they are all done
    finished = []
    for run in runs:
        when = _iso_epoch(run.get("completed_at")) if isinstance(run, dict) and run.get("status") == "completed" else None
        if when is None:
            return None
        finished.append(when)
    return max(finished)


def _iso_epoch(value) -> Optional[int]:
    if not isinstance(value, str):
        return None
    try:
        return int(datetime.datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return None


def pr_closed(url: str) -> Optional[bool]:
    """Cached :func:`fetch_pr_closed` for one PR URL; None for a URL that names no PR."""
    match = _PR_URL_RE.search(url)
    if match is None:
        return None
    key = (match[1].lower(), match[2].lower(), int(match[3]))
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
    if hit is not None and hit[0] > now:
        return hit[1]
    closed = fetch_pr_closed(*key)
    with _cache_lock:
        _cache[key] = (now + _TTL_SECONDS, closed)
    return closed


def all_closed(urls: Iterable[str]) -> bool:
    """True only when there is at least one PR and GitHub reports every one closed."""
    unique = list(dict.fromkeys(urls))
    return bool(unique) and all(pr_closed(url) is True for url in unique)


def ci_finished_at(url: str) -> Optional[int]:
    """Cached :func:`fetch_ci_finished_at` for one PR URL; None for a URL that names no PR."""
    match = _PR_URL_RE.search(url)
    if match is None:
        return None
    key = (match[1].lower(), match[2].lower(), int(match[3]))
    now = time.monotonic()
    with _cache_lock:
        hit = _ci_cache.get(key)
    if hit is not None and hit[0] > now:
        return hit[1]
    finished = fetch_ci_finished_at(*key)
    with _cache_lock:
        _ci_cache[key] = (now + _TTL_SECONDS, finished)
    return finished


def ci_finished_since(urls: Iterable[str], since: int) -> bool:
    """True when the exact-head CI of at least one linked PR finished strictly after ``since``."""
    return any((done := ci_finished_at(url)) is not None and done > since for url in dict.fromkeys(urls))


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()
        _ci_cache.clear()
