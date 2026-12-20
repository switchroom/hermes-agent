"""Tests for ``hermes plugins validate`` (hermes_cli/plugin_validate.py).

Static manifest checks + subprocess-isolated capability probing against a
recording stub context.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import hermes_yaml as yaml

from hermes_cli.plugin_validate import validate_plugin_dir
from hermes_cli.plugin_validate_desktop import desktop_surface_hits, is_desktop_surface


def _make_plugin(
    tmp_path: Path,
    *,
    manifest: dict,
    init_py: str = "def register(ctx):\n    pass\n",
) -> Path:
    d = tmp_path / manifest.get("name", "fixture-plugin")
    d.mkdir(parents=True, exist_ok=True)
    (d / "plugin.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    (d / "__init__.py").write_text(init_py, encoding="utf-8")
    return d


def _portable_plugin(root: Path, servers: dict, declarations: dict) -> Path:
    from hermes_cli.agent_plugins import MCP_SCHEMA_V1, PLUGIN_SCHEMA_V1

    root.mkdir()
    (root / "plugin.json").write_text(json.dumps({
        "$schema": PLUGIN_SCHEMA_V1,
        "name": "example-plugin",
        "extensions": {"com.nousresearch.hermes": {"servers": declarations}},
    }), encoding="utf-8")
    (root / "mcp.json").write_text(json.dumps({
        "$schema": MCP_SCHEMA_V1,
        "mcpServers": servers,
    }), encoding="utf-8")
    return root


BASE_MANIFEST = {
    "name": "fixture-plugin",
    "version": "1.0.0",
    "description": "A fixture plugin.",
}


def test_validate_cli_probes_synced_environment_python(tmp_path, monkeypatch):
    """Validation must use the PM environment selected by sync, not this process's old interpreter."""
    from hermes_cli import plugin_validate, plugins_cmd_catalog
    import pm
    import pm.environments as pm_environments
    import pm.paths as pm_paths

    plugin_dir = _make_plugin(tmp_path, manifest=dict(BASE_MANIFEST))
    selected_python = tmp_path / "selected" / "bin" / "python"
    selected_python.parent.mkdir(parents=True)
    selected_python.touch()
    monkeypatch.setattr(pm, "sync_venv", lambda **kwargs: None)
    monkeypatch.setattr(pm_environments, "project_python", lambda _root: selected_python)
    monkeypatch.setattr(pm_environments, "selected_venv", lambda _root: selected_python.parent.parent)
    monkeypatch.setattr(pm_environments, "venv_command", lambda _root, _venv: [str(selected_python)])
    monkeypatch.setattr(pm_environments, "activation_environment", lambda _root: {"VIRTUAL_ENV": "selected"})
    monkeypatch.setattr(pm_paths, "repo_root", lambda: tmp_path)
    probed = {}

    def record_probe(_plugin_dir, _manifest, probe=None):
        probed["probe"] = probe
        return {}, ""

    monkeypatch.setattr(plugin_validate, "_run_capability_probe", record_probe)
    try:
        plugins_cmd_catalog.cmd_validate(str(plugin_dir), as_json=True, install_deps=True)
    except SystemExit as exc:
        assert exc.code == 0
    else:
        raise AssertionError("cmd_validate should exit with the validation report")
    probe = probed.get("probe")
    assert isinstance(probe, tuple)
    assert probe[0] == [str(selected_python)]
    assert probe[1]["VIRTUAL_ENV"] == "selected"


class TestCapabilityProbe:


    def test_capability_probe_uses_supplied_environment_python(self, tmp_path, monkeypatch):
        from types import SimpleNamespace
        from hermes_cli import plugin_validate

        d = _make_plugin(tmp_path, manifest=dict(BASE_MANIFEST))
        selected_python = tmp_path / "selected" / "bin" / "python"
        calls = {}

        def fake_run(command, **kwargs):
            calls["command"] = command
            return SimpleNamespace(
                stdout=f"{plugin_validate._PROBE_SENTINEL}{{}}\n",
                stderr="",
                returncode=0,
            )

        monkeypatch.setattr(plugin_validate.subprocess, "run", fake_run)
        recorded, error = plugin_validate._run_capability_probe(
            d, dict(BASE_MANIFEST), ([str(selected_python)], {})
        )

        assert calls["command"][0] == str(selected_python)
        assert recorded == {}
        assert not error


    # Discord is a platform core bundles whose ``hermes-discord`` toolset carries its own extras.
    _DISCORD_TOOLS = ["discord", "discord_admin"]


class TestDesktopSurface:
    """Catalog-listed desktop plugins must stay inside the SDK surface: the renderer loader gives
    plugin.js full app authority, so app-chunk imports and the like are refused at admission. Prototype
    writes are not linted (review reads them by hand): a bundled library's own classes look the same."""

    def _desktop_plugin(self, tmp_path, js: str) -> Path:
        d = tmp_path / "desk"
        (d / "desktop").mkdir(parents=True)
        (d / "plugin.yaml").write_text(yaml.safe_dump(dict(BASE_MANIFEST, name="desk")), encoding="utf-8")
        (d / "desktop" / "plugin.js").write_text(js, encoding="utf-8")
        return d


OAUTH_MANIFEST = dict(BASE_MANIFEST, requires_env=[{"name": "FIXTURE_CLIENT_ID"}, {"name": "FIXTURE_CLIENT_SECRET"}])


def _oauth_entry(**overrides) -> dict:
    entry = {"id": "google", "authorize_url": "https://accounts.example.com/o/oauth2/auth",
             "token_url": "https://oauth2.example.com/token", "scopes": ["https://api.example.com/auth/docs"],
             "client_id_env": "FIXTURE_CLIENT_ID", "client_secret_env": "FIXTURE_CLIENT_SECRET",
             "hosts": ["docs.example.com"]}
    return {**entry, **overrides}


