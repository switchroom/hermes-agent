"""A read-only (bind-mounted) config.yaml must not strand a publication journal."""
import base64
import errno
import hashlib
import json
import os

import pytest

CONFIG = b"plugins:\n  enabled: [feishu]\n  disabled: []\nmodel: m\n"


@pytest.fixture
def prepared(tmp_path, monkeypatch):
    from pm import paths

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.setattr(paths, "repo_root", lambda: repo)
    (home / "config.yaml").write_bytes(CONFIG)
    return home, repo


def _journal(repo, home, previous, after=b"changed\n", **extra):
    from pm.environments import install_state_dir, runtime_facts_path
    from pm.filesystem import file_digest

    path = install_state_dir(repo) / "publication.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"config": str(home / "config.yaml"),
           "previous": base64.b64encode(previous).decode() if previous is not None else None,
           "facts_before": file_digest(runtime_facts_path(repo)),
           "config_after": hashlib.sha256(after).hexdigest(), **extra}
    path.write_bytes(json.dumps(row).encode())
    return path


def _ebusy(*_a, **_k):
    raise OSError(errno.EBUSY, "Device or resource busy")


def test_recovery_skips_rewrite_when_config_already_equals_previous(prepared, monkeypatch):
    from hermes_cli import runtime_state

    home, repo = prepared
    journal = _journal(repo, home, CONFIG)
    monkeypatch.setattr(os, "replace", _ebusy)
    runtime_state.recover_publication(repo)
    assert not journal.exists()
    assert (home / "config.yaml").read_bytes() == CONFIG


def test_recovery_skips_rewrite_when_config_absent_and_previous_none(prepared, monkeypatch):
    from hermes_cli import runtime_state

    home, repo = prepared
    (home / "config.yaml").unlink()
    journal = _journal(repo, home, None)
    monkeypatch.setattr(os, "replace", _ebusy)
    runtime_state.recover_publication(repo)
    assert not journal.exists()


def test_recovery_still_rolls_back_the_proposed_bytes(prepared):
    from hermes_cli import runtime_state

    home, repo = prepared
    after = b"plugins:\n  enabled: [a]\n"
    (home / "config.yaml").write_bytes(after)
    journal = _journal(repo, home, CONFIG, after)
    runtime_state.recover_publication(repo)
    assert (home / "config.yaml").read_bytes() == CONFIG
    assert not journal.exists()


def test_recovery_still_refuses_unrelated_bytes(prepared):
    from hermes_cli import runtime_state

    home, repo = prepared
    (home / "config.yaml").write_bytes(b"something: else\n")
    journal = _journal(repo, home, CONFIG)
    with pytest.raises(RuntimeError, match="config changed after publication began"):
        runtime_state.recover_publication(repo)
    assert journal.exists()
    assert (home / "config.yaml").read_bytes() == b"something: else\n"


def test_publish_removes_its_journal_when_config_is_unwritable(prepared, monkeypatch):
    from hermes_cli.runtime_state import runtime_lock
    from pm import publication
    from pm.environments import install_state_dir

    home, repo = prepared
    real = publication.durable_write_bytes

    def write(path, data, *a, **k):
        if path.name == "config.yaml":
            raise OSError(errno.EROFS, "Read-only file system")
        return real(path, data, *a, **k)

    monkeypatch.setattr(publication, "durable_write_bytes", write)
    with runtime_lock(repo):
        change = publication.PluginSelection({"home": str(home), "enabled": ["feishu", "qqbot"], "disabled": []})
        with pytest.raises(OSError) as err:
            change.publish(repo)
    assert err.value.errno == errno.EROFS
    assert not (install_state_dir(repo) / "publication.json").exists()
    assert (home / "config.yaml").read_bytes() == CONFIG
