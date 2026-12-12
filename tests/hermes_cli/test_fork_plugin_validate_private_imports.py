"""``hermes plugins validate`` warns (never fails) on imports of private Hermes core modules."""

from __future__ import annotations

from pathlib import Path

import hermes_yaml as yaml
import pytest

from hermes_cli.plugin_validate import validate_plugin_dir


def _plugin(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True)
    (root / "plugin.yaml").write_text(yaml.safe_dump({"name": root.name, "version": "1.0.0", "description": "x"}),
                                      encoding="utf-8")
    files = {"__init__.py": "def register(ctx):\n    pass\n", **files}
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    return root


def _private_warnings(report) -> list[str]:
    return [w for w in report.warnings if w.startswith("private core imports")]


_PLATFORM_PLUGIN_SEAMS = (
    ("hermes_time", "deadline_clock"),
    ("gateway.platforms.access_policy_mixin", "OwnAccessPolicyMixin"),
    ("approval.gate", "resolve_gateway_approval"),
    ("approval.clarify_gateway", "get_pending"),
    ("approval.clarify_gateway", "resolve_gateway_clarify"),
    ("approval.clarify_gateway", "mark_awaiting_text"),
    ("gateway.platforms.helpers", "platform_http_client"),
    ("gateway.platforms.base", "ssrf_redirect_guard"),
    ("utils.url_safety", "create_ssrf_safe_async_client"),
    ("utils.url_safety", "is_safe_url"),
    ("gateway.platforms._http_client_limits", "platform_httpx_limits"),
    ("hermes_cli.gateway_setup_wizard", "print_setup_header"),
    ("hermes_cli.gateway_setup_wizard", "confirm_reconfigure"),
    ("hermes_cli.gateway_setup_wizard", "offer_home_channel"),
    ("hermes_cli.gateway_setup_wizard", "save_env_values"),
    ("hermes_cli.gateway_setup_wizard", "prompt_csv"),
)


_SKILL_CATALOG_SEAMS = (
    ("tools.skills_tool", "find_all_skills"), ("tools.skills_tool", "sort_skills"),
    ("tools.skills_tool", "skill_search_dirs"), ("tools.skills_tool", "locate_skill"),
    ("tools.skills_tool", "skill_lookup_path_error"), ("tools.skills_sync", "dir_hash"),
    ("tools.skill_usage", "read_skill_name"),
)


def test_strict_config_inspection_is_public_and_preserves_invalid_input(tmp_path, monkeypatch):
    """Maintenance plugins can reject ambiguous raw policy before using the merged config."""
    from hermes_cli.config_backend import read_config_doc_readonly
    from hermes_cli.managed_scope import get_managed_dir

    home, managed = tmp_path / "home", tmp_path / "managed"
    home.mkdir()
    managed.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_CONFIG_BACKEND", "file")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    assert get_managed_dir() == managed

    user_path, managed_path = home / "config.yaml", managed / "config.yaml"
    with pytest.raises(FileNotFoundError):
        read_config_doc_readonly(user_path)
    user_path.write_text("null\n", encoding="utf-8")
    managed_path.write_text("plugins: null\n", encoding="utf-8")
    assert read_config_doc_readonly(user_path) is None
    assert read_config_doc_readonly(managed_path) == {"plugins": None}
    user_path.write_text("- ambiguous\n", encoding="utf-8")
    assert read_config_doc_readonly(user_path) == ["ambiguous"]
    user_path.write_text("plugins: [\n", encoding="utf-8")
    with pytest.raises(yaml.YAMLError):
        read_config_doc_readonly(user_path)
    assert user_path.read_text(encoding="utf-8") == "plugins: [\n"

    missing_scope = tmp_path / "missing-managed"
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(missing_scope))
    assert get_managed_dir() is None
    assert not missing_scope.exists()

    plugin = _plugin(tmp_path / "maintenance", {"policy.py": (
        "from hermes_cli.config_backend import read_config_doc_readonly\n"
        "from hermes_cli.managed_scope import get_managed_dir\n"
        "from hermes_cli.config_backend import write_config_document\n"
    )})
    [warning] = _private_warnings(validate_plugin_dir(plugin))
    sites = warning.split("release): ", 1)[1].split(". Use ctx.*")[0].split("; ")
    assert sites == ["policy.py:3 hermes_cli.config_backend.write_config_document"], sites


_ROOT = Path(__file__).resolve().parents[2]


def _published_entries() -> list[str]:
    import json

    data = json.loads((_ROOT / "hermes_cli" / "data" / "plugin_api.json").read_text(encoding="utf-8-sig"))
    return [entry for group in data["groups"] for entry in group["entries"]]


