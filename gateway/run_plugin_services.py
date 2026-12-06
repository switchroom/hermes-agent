"""Plugin profile-service lifecycle for GatewayRunner (``PluginContext.register_profile_service``)."""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from types import SimpleNamespace

logger = logging.getLogger("gateway.run")

# Upper bound on waiting for cancelled profile services during shutdown.
PROFILE_SERVICE_STOP_TIMEOUT = 5.0


class GatewayPluginServicesMixin:
    """Run each registered profile service inside its owning profile scope."""

    _profile_service_stop: asyncio.Event | None = None
    _profile_service_tasks: list[asyncio.Task] = []

    def _start_plugin_profile_services(self) -> None:
        """Start each registered profile service in its owning profile scope."""
        from gateway.run import _multiplex_profile_homes, _profile_runtime_scope
        from hermes_cli.plugins import get_plugin_manager
        from hermes_constants import get_hermes_home

        # Startup must not lose references to still-running services on a repeated call.
        if any(not task.done() for task in getattr(self, "_profile_service_tasks", ())):
            return
        stop_event = getattr(self, "_profile_service_stop", None)
        if stop_event is None or stop_event.is_set():
            stop_event = asyncio.Event()
            self._profile_service_stop = stop_event
        self._profile_service_tasks = []

        active_profile = (
            os.getenv("HERMES_PROFILE") or os.getenv("HERMES_AGENT_PROFILE") or "default"
        ).strip() or "default"
        profiles = [(active_profile, Path(get_hermes_home()))]
        if getattr(self.config, "multiplex_profiles", False):
            profiles.extend(
                (name, Path(home))
                for name, home in _multiplex_profile_homes(self.config)
                if name != active_profile
            )

        seen_homes: set[Path] = set()
        for profile_name, profile_home in profiles:
            # A logical launch name and `default` may refer to the same home.
            # Home ownership, not the spelling of a routing alias, owns services.
            resolved_home = profile_home.resolve()
            if resolved_home in seen_homes:
                continue
            seen_homes.add(resolved_home)
            with _profile_runtime_scope(profile_home):
                runtime = SimpleNamespace(
                    profile_home=str(get_hermes_home()),
                    profile_name=profile_name,
                    stop_event=stop_event,
                    gateway=self,
                )
                try:
                    services = list(get_plugin_manager()._profile_services)
                except Exception:
                    logger.debug(
                        "Could not load plugin profile services for %s",
                        profile_name,
                        exc_info=True,
                    )
                    continue
                for name, factory in services:
                    try:
                        task = asyncio.create_task(
                            factory(runtime), name=f"profile-service:{profile_name}:{name}"
                        )
                    except Exception:
                        logger.exception(
                            "Failed to start plugin profile service %s for profile %s",
                            name,
                            profile_name,
                        )
                        continue
                    self._profile_service_tasks.append(task)
                    logger.info(
                        "Started plugin profile service %s for profile %s",
                        name,
                        profile_name,
                    )

    async def _stop_plugin_profile_services(self) -> None:
        stop_event = getattr(self, "_profile_service_stop", None)
        if stop_event is not None and not stop_event.is_set():
            stop_event.set()
        tasks = list(getattr(self, "_profile_service_tasks", []) or [])
        self._profile_service_tasks = []
        if not tasks:
            return
        for task in tasks:
            task.cancel()
        # Bounded: a profile service that swallows CancelledError (or blocks in a finally)
        # must not hold the whole shutdown path open forever.
        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=PROFILE_SERVICE_STOP_TIMEOUT,
            )
        except TimeoutError:
            logger.warning(
                "plugin profile services did not stop within %.0fs: %s",
                PROFILE_SERVICE_STOP_TIMEOUT,
                ", ".join(sorted(t.get_name() for t in tasks if not t.done())) or "unknown",
            )
