"""Camofox left core for the ``camofox`` catalog plugin: a home that ran core's Camofox backend gets the
plugin once, and its core-era ``browser`` toolset (Camofox's browser_* tools then; browser_exec now) becomes
the plugin's ``camofox`` toolset, a one-time conversion a later run never undoes.

Real config/.env files under temp homes, a fixture catalog dir; the network install is a stand-in.
"""

from __future__ import annotations

from pathlib import Path

import pytest

import hermes_cli.left_core_migration as lcm
from hermes_cli.left_core_migration import migrate as lcm_migrate
import hermes_yaml as yaml
from hermes_cli.config_defaults import DEFAULT_CONFIG

_CATALOG_ENTRY = """\
name: camofox
repo: https://github.com/NousResearch/hermes-official-plugins
sha: 0123456789abcdef0123456789abcdef01234567
subdir: camofox
description: Camofox anti-detection browser backend (fixture).
maintainer: NousResearch
tier: official
category: tools
capabilities:
  provides_tools: [browser_navigate]
  provides_hooks: []
  provides_middleware: []
  requires_env: []
"""


@pytest.fixture(autouse=True)
def _fresh(monkeypatch, tmp_path):
    monkeypatch.setattr(lcm_migrate, "_attempted", set())
    for name in ("CAMOFOX_URL", "BROWSER_CDP_URL"):
        monkeypatch.delenv(name, raising=False)
    managed = tmp_path / "managed"
    managed.mkdir()
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed))
    from hermes_cli import plugin_catalog
    catalog = tmp_path / "catalog"
    catalog.mkdir()
    (catalog / "camofox.yaml").write_text(_CATALOG_ENTRY, encoding="utf-8")
    monkeypatch.setattr(plugin_catalog, "get_catalog_dir", lambda: catalog)
    monkeypatch.setattr(plugin_catalog, "fetch_live_catalog", lambda **_: None)
    return catalog


def _home(tmp_path: Path, name: str = "home", *, env: str = "", config: dict | None = None) -> Path:
    home = tmp_path / name
    home.mkdir(parents=True)
    if env:
        (home / ".env").write_text(env, encoding="utf-8")
    if config is not None:
        (home / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    return home


def _config(home: Path) -> dict:
    return yaml.safe_load((home / "config.yaml").read_text(encoding="utf-8")) or {}


def _installer(home: Path, calls: list):
    def install(name):
        calls.append(name)
        (home / "plugins" / name).mkdir(parents=True)
        return {"ok": True}
    return install


def _resolved(home: Path, platform: str, monkeypatch) -> set[str]:
    from tools import toolsets
    monkeypatch.setattr(toolsets, "_plugin_toolset_view", lambda: ({"camofox"}, {}))
    return toolsets._get_platform_tools(_config(home), platform, include_default_mcp_servers=False)


def _boot(home: Path, monkeypatch, said: list | None = None) -> list[str]:
    """Agent start for *home* (``recover_at_startup``), the plugin install a stand-in."""
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("HERMES_DISABLE_LAZY_INSTALLS", raising=False)
    monkeypatch.setattr(lcm_migrate, "_install_into", lambda target, consent=None: _installer(target, []))
    return lcm.recover_at_startup(say=said.append if said is not None else lambda _m: None)


def _migrate_config(home: Path) -> None:
    from hermes_cli.config import migrate_config
    from hermes_constants import reset_hermes_home_override, set_hermes_home_override
    token = set_hermes_home_override(home)
    try:
        migrate_config(interactive=False, quiet=True)
    finally:
        reset_hermes_home_override(token)


_SPLIT_ENV = "CAMOFOX_URL=http://localhost:9377\n"
_SPLIT_TOOLSETS = {"cli": ["terminal", "browser", "file"]}


def _bundled(tmp_path: Path, monkeypatch, *, ships: bool) -> Path:
    """Point the bundled plugin tree at a temp dir, with or without ``camofox`` in it (an image's layout)."""
    bundled = tmp_path / "bundled"
    (bundled / "camofox" if ships else bundled).mkdir(parents=True)
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    return bundled


def test_a_post_split_home_with_the_bundled_plugin_is_not_warned(tmp_path, monkeypatch):
    """A distribution ships camofox in the bundled tree: it loads from there, so the home is not told it lacks it."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "launch"))
    _bundled(tmp_path, monkeypatch, ships=True)
    home = _home(tmp_path, env=_SPLIT_ENV, config={"_config_version": 52, "platform_toolsets": _SPLIT_TOOLSETS})
    said = []
    assert lcm_migrate._pending(home, say=said.append, backoff=True) == []
    assert said == []
    assert not (home / "cache" / "left-core-camofox.failed").exists()
    assert not (home / "plugins" / "camofox").exists()


def test_a_post_split_home_without_the_plugin_anywhere_is_still_warned(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "launch"))
    _bundled(tmp_path, monkeypatch, ships=False)
    home = _home(tmp_path, env=_SPLIT_ENV, config={"_config_version": 52, "platform_toolsets": _SPLIT_TOOLSETS})
    said = []
    assert lcm_migrate._pending(home, say=said.append, backoff=True) == []
    assert len(said) == 1 and "hermes plugins install camofox" in said[0]
    assert (home / "cache" / "left-core-camofox.failed").exists()


def test_a_predates_split_home_with_the_bundled_plugin_installs_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "launch"))
    _bundled(tmp_path, monkeypatch, ships=True)
    home = _home(tmp_path, env=_SPLIT_ENV, config={"platform_toolsets": _SPLIT_TOOLSETS})
    assert lcm.migrate_home(home, install=lambda name: pytest.fail("bundled: nothing to install"),
                            say=lambda _m: None) == []
    assert not (home / "plugins" / "camofox").exists()
    from hermes_cli.left_core_migration import rows as table
    feature = next(f for f in table.LEFT_CORE if f.plugin == "camofox")
    assert lcm_migrate._marked(lcm_migrate._read_config(home), lcm_migrate._INSTALLED_KEY, feature)


@pytest.mark.parametrize("ships", [False, True])
def test_a_removed_auto_placed_home_copy_stays_the_users_removal(tmp_path, monkeypatch, ships):
    """_placed_copy_removed reads the home's own tree only: the bundled copy neither hides nor fakes a removal."""
    from hermes_cli.left_core_migration import homes
    _bundled(tmp_path, monkeypatch, ships=ships)
    home = _home(tmp_path)
    assert not homes._placed_copy_removed(home, "camofox")  # nothing was ever placed
    homes._placed(home, "camofox").parent.mkdir(parents=True)
    homes._placed(home, "camofox").touch()
    assert homes._placed_copy_removed(home, "camofox")
    assert not homes.plugin_present("camofox", home)
    assert homes.plugin_available("camofox", home) is ships


@pytest.mark.parametrize("ships", [False, True])
def test_a_provider_or_command_recovers_only_when_its_plugin_is_nowhere(tmp_path, monkeypatch, ships):
    """Naming a left-core provider or command starts the plugin install, unless the image already ships it."""
    from types import SimpleNamespace

    bundled = tmp_path / "bundled"
    bundled.mkdir()
    if ships:
        (bundled / "gone").mkdir()
    monkeypatch.setenv("HERMES_BUNDLED_PLUGINS", str(bundled))
    monkeypatch.setenv("HERMES_HOME", str(_home(tmp_path)))
    feature = SimpleNamespace(plugin="gone", cli="gone", command=None, old_cli=(), providers=("gone-provider",))
    recovered = []
    monkeypatch.setattr(lcm_migrate.table, "LEFT_CORE", (feature,))
    monkeypatch.setattr(lcm_migrate, "_provider_feature", lambda _name: feature)
    monkeypatch.setattr(lcm_migrate, "feature_in_use", lambda *_a, **_k: True)
    monkeypatch.setattr(lcm_migrate, "recover_at_startup", lambda **_k: recovered.append("ran"))

    lcm_migrate.recover_for_provider("gone-provider")
    lcm_migrate.recover_for_command("gone")

    assert recovered == ([] if ships else ["ran", "ran"])
