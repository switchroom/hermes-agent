"""Fork-side allowances for the size and complexity ratchets (fork-only file).

This fork carries a few lines of house behaviour inside modules that NousResearch owns. Nous keeps
those modules just under its own caps, so any house line there trips ``FILE_LINES`` or ``CC``. The
remedies the ratchet suggests (move a Nous function to another module, extract a helper from a Nous
function, add a ``# health: allow`` comment to the file) all edit Nous's code, and every such edit
conflicts or silently goes stale on the next Nous sync.

So the allowance lives here instead. When a Nous sync, or putting Nous code back where Nous has it,
trips a size or complexity cap on a Nous-owned module, add a line to ``ALLOW``. Never move or reshape
Nous code, and never annotate a Nous file, to satisfy the ratchet.

Only the structural metrics can be allowed here. Pattern rules (swallowed exceptions, missing
timeouts, ...) stay enforced on house code everywhere; a restored Nous line that trips one is already
excused by the trusted upstream parent (``--inherited-upstream`` in ``fork_cli.py``).

The ty new-error gate (``scripts/ci/lint_baseline.py``, run through ``fork_lint_baseline.py``) has the same problem and no trusted parent:
a type error Nous already carries on its own main reads as "new" here the moment its line arrives or
moves back, and the gate's remedy is a ``# ty: ignore`` on Nous's line. ``TY_GRANDFATHERED`` names
those diagnostics instead, by the gate's own identity (path, rule, message), and they are dropped
from both reports before the gate compares them. List only errors that exist on Nous main; house
code fixes its own.
"""

from __future__ import annotations

import json

from scripts.code_health.model import MODULE_SCOPE, Finding

ALLOWABLE_RULES = frozenset({"FILE_LINES", "CC", "FUNC_LINES", "NESTING"})

_NOUS_SIZE = "Nous-owned module with a few house lines; splitting or trimming it would conflict on every sync"

# (path, rule, scope) -> why. ``scope`` is ``MODULE_SCOPE`` for FILE_LINES, else the function's qualname.
ALLOW: dict[tuple[str, str, str], str] = {
    ("agent/auxiliary_client.py", "FILE_LINES", MODULE_SCOPE): _NOUS_SIZE,
    ("agent/tool_executor.py", "FILE_LINES", MODULE_SCOPE): _NOUS_SIZE,
    ("approval/gate.py", "FILE_LINES", MODULE_SCOPE): _NOUS_SIZE,
    ("gateway/run_busy.py", "FILE_LINES", MODULE_SCOPE): _NOUS_SIZE,
    ("gateway/run_inbound.py", "FILE_LINES", MODULE_SCOPE): _NOUS_SIZE,
    ("gateway/run_notifications.py", "FILE_LINES", MODULE_SCOPE): _NOUS_SIZE,
    ("gateway/session_authority.py", "FILE_LINES", MODULE_SCOPE): _NOUS_SIZE,
    ("gateway/session_authority.py", "CC", "SessionAuthority._claim_with_retry"):
        "Nous's function plus the house readiness-wake re-check; Nous's own branches stay inline",
    ("hermes_cli/config_defaults.py", "FILE_LINES", MODULE_SCOPE): _NOUS_SIZE,
    ("hermes_cli/kanban_db.py", "FILE_LINES", MODULE_SCOPE): _NOUS_SIZE,
    ("hermes_cli/kanban_db_dispatch.py", "FILE_LINES", MODULE_SCOPE): _NOUS_SIZE,
    ("terminal_backends/process_registry.py", "FILE_LINES", MODULE_SCOPE): _NOUS_SIZE,
    ("tests/gateway/test_slack.py", "FILE_LINES", MODULE_SCOPE): _NOUS_SIZE,
    ("tools/computer_use/tool.py", "FILE_LINES", MODULE_SCOPE): _NOUS_SIZE,
    ("tests/hermes_cli/test_web_server.py", "FILE_LINES", MODULE_SCOPE):
        "Nous-owned test module; Nous's session-token test is back where Nous keeps it",
}


def apply_fork_allows(findings: list[Finding], allow: dict[tuple[str, str, str], str] | None = None) -> None:
    """Mark findings the fork allowlist names as allowed, with the listed reason.

    A finding already allowed by an in-file comment keeps that reason. An entry for a rule outside
    ``ALLOWABLE_RULES`` is ignored, so this table cannot waive a pattern rule.
    """
    table = ALLOW if allow is None else allow
    for finding in findings:
        if finding.allowed_reason is not None or finding.rule not in ALLOWABLE_RULES:
            continue
        reason = table.get((finding.path, finding.rule, finding.scope))
        if reason:
            finding.allowed_reason = f"fork allowlist (scripts/code_health/fork_allow.py): {reason}"


_MIXIN = "missing-attribute"


def _self_lacks(method: str, attribute: str) -> str:
    return f"Object of type `Self@{method}` has no attribute `{attribute}`"


def _not_on_none(attribute: str) -> str:
    return f"Attribute `{attribute}` is not defined on `None` in union `Unknown | None`"


def _unresolved_on_crash_sweep(attribute: str) -> str:
    return (f"Unresolved attribute `{attribute}` on type `def detect_crashed_workers(conn: Connection, "
            "board: str | None = None) -> list[str]`")


def _probe_argument(function: str, expected_first: str, found_first: str) -> str:
    return (f"Argument to function `{function}` is incorrect: "
            f"Expected `tuple[{expected_first}, dict[str, str]] | None`, "
            f"found `tuple[{found_first}, dict[str, str]] | None`")


def _undefined(name: str) -> str:
    return f"Name `{name}` used when not defined"


_UNRESOLVED = "unresolved-reference"
# Nous's split TUI modules run in ``tui_gateway.server``'s namespace (``bind_module``), so ty cannot
# see these names from the module that uses them.
_TUI_SERVER_NAMES = ("_stdio_transport", "_transport_auth_user_id", "current_transport")

# (path, ty rule, message) of type errors Nous main carries on its own lines.
TY_GRANDFATHERED: frozenset[tuple[str, str, str]] = frozenset({
    ("gateway/slash_commands.py", _MIXIN, _self_lacks("_handle_voice_command", "_voice_mode")),
    ("gateway/platforms/api_server.py", "missing-union-attribute", _not_on_none("json_response")),
    ("gateway/platforms/api_server.py", "missing-union-attribute", _not_on_none("Request")),
    ("gateway/platforms/api_server.py", "missing-union-attribute", _not_on_none("Response")),
    ("gateway/run_agent_cache.py", _MIXIN,
     _self_lacks("_invalidate_session_run_generation", "_restore_pending_one_turn_model_override")),
    ("gateway/run_inbound.py", _MIXIN,
     _self_lacks("_restore_pending_one_turn_model_override", "_is_session_run_current")),
    ("gateway/run_inbound.py", _MIXIN,
     _self_lacks("_restore_pending_one_turn_model_override", "_restore_session_model_override")),
    ("gateway/run_shutdown.py", _MIXIN, _self_lacks("_mark_running_sessions_resume_pending", "async_session_store")),
    ("gateway/run_shutdown.py", _MIXIN, _self_lacks("_stop_drain_active_work", "async_session_store")),
    ("gateway/run_turn.py", _MIXIN, _self_lacks("_run_agent_start_turn_worker", "_RunAgentWorker")),
    ("gateway/run_turn.py", _MIXIN, _self_lacks("_run_agent_start_turn_worker", "_is_session_run_current")),
    ("gateway/run_watchers.py", _MIXIN, _self_lacks("_cache_edge_watcher", "_running")),
    ("hermes_cli/kanban_db_dispatch.py", _MIXIN, _unresolved_on_crash_sweep("_last_auto_blocked")),
    ("hermes_cli/kanban_db_dispatch.py", _MIXIN, _unresolved_on_crash_sweep("_last_rate_limited")),
    ("hermes_cli/plugin_validate.py", "invalid-argument-type",
     _probe_argument("_run_capability_probe", "list[str]", "Path")),
    ("hermes_cli/plugin_validate.py", "invalid-argument-type",
     _probe_argument("_check_capabilities", "Path", "list[str]")),
    ("persistence/sqlite/conversation/_store/timeline.py", "invalid-argument-type",
     "Argument expression after ** must be a mapping type: Found `dict[str, Any] | list[Any]`"),
    ("plugins/context_engine/__init__.py", _UNRESOLVED, _undefined("ContextEngine")),
    ("plugins/cron_providers/__init__.py", _UNRESOLVED, _undefined("CronScheduler")),
    ("terminal_backends/process_registry_output_log.py", _MIXIN, _self_lacks("_log_reader_loop", "_finish_reader")),
    *((path, _UNRESOLVED, _undefined(name))
      for path in ("tui_gateway/methods_session.py", "tui_gateway/session_registry.py")
      for name in _TUI_SERVER_NAMES),
    # Bound onto tui_gateway.server's namespace by agent_factory.register(); Nous main reads it there twice.
    ("tui_gateway/server.py", _UNRESOLVED, _undefined("_scoped_session_provider")),
})


def drop_grandfathered_ty(report: str, grandfathered: frozenset[tuple[str, str, str]] | None = None) -> str:
    """A ty GitLab-format report (the JSON text the gate passes around) without the diagnostics in
    ``TY_GRANDFATHERED``. Anything that is not a JSON list of diagnostics is returned unchanged, so
    the gate still judges, and still fails closed on, a report it cannot read."""
    table = TY_GRANDFATHERED if grandfathered is None else grandfathered
    try:
        entries = json.loads(report)
    except (TypeError, ValueError):
        return report
    if not isinstance(entries, list):
        return report
    kept = [entry for entry in entries if not (isinstance(entry, dict) and _ty_identity(entry) in table)]
    return report if len(kept) == len(entries) else json.dumps(kept)


def _ty_identity(entry: dict) -> tuple[str, str, str]:
    location = entry.get("location")
    path = location.get("path", "") if isinstance(location, dict) else ""
    message = str(entry.get("description", ""))
    rule = str(entry.get("check_name", ""))
    # ty prefixes the description with the rule id; the table holds the message alone.
    return str(path).replace("\\", "/"), rule, message.removeprefix(f"{rule}: ")
