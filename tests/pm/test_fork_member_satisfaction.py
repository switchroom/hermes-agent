"""A venv baked without plugin members stays current while the members need nothing it lacks.

Regression: a container image bakes its stamp with no plugin members, but at runtime every enabled
plugin with a pyproject joins the expected stamp, so a healthy install warned "venv out of sync
with uv.lock". The lock check itself must stay strict: an unsatisfied requirement still reports.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from pm import install
from pm.member_satisfaction import members_satisfied


def _plugin(root: Path, name: str, dependencies: str, extra: str = "") -> Path:
    plugin = root / name
    plugin.mkdir(parents=True)
    (plugin / "plugin.yaml").write_text(f"name: {name}\n", encoding="utf-8")
    (plugin / "pyproject.toml").write_text(
        f'[project]\nname = "{name}"\nversion = "1"\ndependencies = {dependencies}\n{extra}', encoding="utf-8")
    return plugin


def _site(root: Path, **versions: str) -> Path:
    site = root / "site-packages"
    site.mkdir()
    for name, version in versions.items():
        info = site / f"{name}-{version}.dist-info"
        info.mkdir()
        (info / "METADATA").write_text(f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n", encoding="utf-8")
    return site


def test_installed_requirements_satisfy_a_member(tmp_path):
    plugin = _plugin(tmp_path, "honcho", '["honcho-ai>=2.11.0,<3", "httpx>=0.27,<1"]')
    assert members_satisfied([plugin], _site(tmp_path, honcho_ai="2.11.0", httpx="0.28.1"))


@pytest.mark.parametrize("versions", [
    {"httpx": "0.28.1"},                         # requirement not installed
    {"honcho_ai": "2.10.0", "httpx": "0.28.1"},  # installed outside the specifier
])
def test_an_unsatisfied_requirement_is_not_satisfied(tmp_path, versions):
    plugin = _plugin(tmp_path, "honcho", '["honcho-ai>=2.11.0,<3", "httpx>=0.27,<1"]')
    assert not members_satisfied([plugin], _site(tmp_path, **versions))


def test_a_requirement_with_extras_is_not_satisfied_by_the_base_package(tmp_path):
    plugin = _plugin(tmp_path, "socks", '["requests[socks]>=2,<3"]')
    assert not members_satisfied([plugin], _site(tmp_path, requests="2.32.3"))


def test_a_marker_that_excludes_this_interpreter_is_not_required(tmp_path):
    plugin = _plugin(tmp_path, "winonly", '["pywin32>=300; sys_platform == \'nowhere\'"]')
    assert members_satisfied([plugin], _site(tmp_path))


def test_a_member_that_installs_more_than_requirements_is_not_satisfied(tmp_path):
    plugin = _plugin(tmp_path, "extras", '[]', '[project.optional-dependencies]\nfeature = ["httpx"]\n')
    assert not members_satisfied([plugin], _site(tmp_path, httpx="0.28.1"))


@pytest.fixture
def baked(tmp_path, monkeypatch):
    """venv_is_current over a recorded stamp baked without members."""
    from pm import environments, paths
    from pm.packages import Venv
    import pm.workspace

    root = tmp_path / "hermes"
    root.mkdir()
    venv = root / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "pyvenv.cfg").write_text("home = /usr/bin\n", encoding="utf-8")
    (venv / "bin" / "python").write_text("", encoding="utf-8")
    (venv / "bin" / "python").chmod(0o755)
    site = _site(tmp_path, httpx="0.28.1")
    plugin = _plugin(tmp_path, "member", '["httpx>=0.27,<1", "absent-package>=1"]')
    facts = tmp_path / "facts.json"
    monkeypatch.setattr(paths, "repo_root", lambda: root)
    monkeypatch.setattr(paths, "facts_path", lambda: facts)
    monkeypatch.setattr(environments, "runtime_facts_path", lambda *a: tmp_path / "runtime.json")
    monkeypatch.setattr(environments, "selected_venv", lambda root: venv)
    monkeypatch.setattr(environments, "site_packages", lambda venv: site)
    monkeypatch.setattr(Venv, "expected_stamp",
                        lambda self, extras, plugin_dirs=None: "baked" if plugin_dirs == [] else "with-members")
    monkeypatch.setattr(pm.workspace, "build_member_dirs", lambda extras, python=None: [plugin])
    from pm.lock import Facts
    Facts(facts).record_state("venv", "baked", [])
    return plugin


def test_a_baked_stamp_with_unsatisfied_member_still_reports_out_of_sync(baked):
    assert install.venv_is_current() is False


def test_a_baked_stamp_with_satisfied_members_is_current(baked):
    (baked / "pyproject.toml").write_text(
        '[project]\nname = "member"\nversion = "1"\ndependencies = ["httpx>=0.27,<1"]\n', encoding="utf-8")
    assert install.venv_is_current() is True


def test_a_changed_lock_still_reports_out_of_sync(baked, monkeypatch):
    from pm.packages import Venv

    (baked / "pyproject.toml").write_text(
        '[project]\nname = "member"\nversion = "1"\ndependencies = ["httpx>=0.27,<1"]\n', encoding="utf-8")
    monkeypatch.setattr(Venv, "expected_stamp", lambda self, extras, plugin_dirs=None: "changed-lock")
    assert install.venv_is_current() is False
