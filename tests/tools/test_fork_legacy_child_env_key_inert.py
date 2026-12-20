"""The fork once carried ``secrets.child_env: declared``, a mode that held names hydrated by an
external secret source (``secrets.onepassword.env`` and friends) back from spawned children. The
mode is gone: only the native behaviour remains, where such a name is inherited like any other
environment variable. A deployment can still carry the old key (an administrator's managed
config, or a profile's own config.yaml) for a while after it starts an image without the mode.
That leftover key, whatever its value, must be inert: config load and the structure check accept
it, and every spawned child still gets the source-hydrated names. Every child assertion observes
a real child process."""

import pytest

from hermes_cli import env_loader, managed_scope
from tests.tools._child_env_fixtures import child_env, observe_child
from terminal_backends import local

# Source-hydrated names no blocklist enumerates, one of them recorded case-folded.
SOURCE_NAMES = ["CLOUDFLARE_API_TOKEN", "POSTIZ_API_KEY", "HA_ACCESS_TOKEN"]
LEGACY_VALUES = ["declared", "inherit", "all", "true"]

BUILDERS = [
    pytest.param(lambda: local._make_run_env({}), id="terminal"),
    pytest.param(lambda: local._sanitize_subprocess_env(local.routed_terminal_base()), id="background"),
    pytest.param(lambda: local.build_subprocess_env(), id="script"),
    pytest.param(lambda: local.hermes_subprocess_env(), id="helper"),
    pytest.param(lambda: local.served_profile_child_env(inherit_credentials=False), id="browser"),
]


@pytest.fixture
def legacy_key(monkeypatch, child_env, request):  # health: allow F811 -- pytest fixture name doubles as the parameter, the shape every file in tests/tools uses
    """A profile whose managed config AND own config.yaml both still carry the removed key, with
    names a secret source hydrated into this process."""
    value = getattr(request, "param", "declared")
    for name in SOURCE_NAMES:
        monkeypatch.setenv(name, "fake-" + name)
    monkeypatch.setattr(env_loader, "_SECRET_SOURCES", {n: "onepassword" for n in SOURCE_NAMES[:2]})
    monkeypatch.setattr(env_loader, "_SOURCE_SUPPLIED_NAMES", {SOURCE_NAMES[2].lower()})
    doc = "secrets:\n  child_env: " + value + "\n"
    home = child_env / "hermes"
    home.mkdir(exist_ok=True)
    (home / "config.yaml").write_text(doc, encoding="utf-8")
    managed_dir = child_env / "managed"
    managed_dir.mkdir()
    (managed_dir / "config.yaml").write_text(doc, encoding="utf-8")
    monkeypatch.setenv("HERMES_MANAGED_DIR", str(managed_dir))
    managed_scope.invalidate_managed_cache()
    try:
        yield child_env
    finally:
        managed_scope.invalidate_managed_cache()


@pytest.mark.parametrize("legacy_key", LEGACY_VALUES, indirect=True)
@pytest.mark.parametrize("builder", BUILDERS)
def test_leftover_key_withholds_nothing_from_a_child(legacy_key, builder):
    observed = observe_child(builder(), SOURCE_NAMES)
    assert observed == {k: "fake-" + k for k in SOURCE_NAMES}


@pytest.mark.parametrize("builder", BUILDERS)
def test_child_env_carries_no_source_name_stamp(legacy_key, builder):
    # The removed mode stamped the hydrated names into every child env for its workers to read.
    assert "HERMES_SOURCE_SUPPLIED_NAMES" not in builder()


@pytest.mark.parametrize("legacy_key", LEGACY_VALUES, indirect=True)
def test_leftover_key_loads_and_passes_the_structure_check(legacy_key):
    from hermes_cli.config import load_config, validate_config_structure
    config = load_config()
    assert isinstance(config["secrets"], dict)
    # The known sections beside the stray scalar are intact.
    assert isinstance(config["secrets"]["onepassword"], dict)
    assert validate_config_structure(config) == []
    assert validate_config_structure() == []


@pytest.mark.parametrize("legacy_key", LEGACY_VALUES, indirect=True)
def test_leftover_key_does_not_disturb_secret_source_resolution(legacy_key):
    from agent.secret_sources.registry import bootstrap_token_names, enabled_source_names
    secrets_cfg = env_loader._load_secrets_config(legacy_key / "hermes")
    assert "child_env" in secrets_cfg  # the precondition: the stray key is really read
    assert enabled_source_names(secrets_cfg, legacy_key / "hermes") == frozenset()
    assert bootstrap_token_names(secrets_cfg) == bootstrap_token_names({})


def test_the_key_is_not_a_default():
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    assert "child_env" not in DEFAULT_CONFIG["secrets"]
