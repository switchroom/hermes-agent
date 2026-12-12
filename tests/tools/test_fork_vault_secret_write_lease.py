"""Fork-only: plugin secret writes re-admit the display lease (moved out of Nous's test_browser_vault_page_backend.py)."""
from __future__ import annotations

import pytest

from tests.tools import test_browser_vault_page_backend as _nous

SECRET = _nous.SECRET
page = _nous.page


@pytest.mark.platforms("linux")
def test_plugin_secret_write_readmits_display_lease(page, monkeypatch):
    from hermes_constants import hermes_home_key
    from tools import browser_vault_tool
    from browser import session as browser_session
    from bots.desktop import lease, runtime

    fake, _meta = page
    home = hermes_home_key()
    monkeypatch.setattr(browser_session, "session_for_task", lambda task_id: {
        "home_key": home, "features": {"local": True}})
    monkeypatch.setattr(runtime, "published_env", lambda: {"DISPLAY": ":37"})
    lease.acquire("viewer", profile_key=home)
    try:
        out = browser_vault_tool._eval_js_secret("task", SECRET)
        assert out.get("code") == "human_has_control"
        assert fake.calls == []
    finally:
        lease.release("viewer", profile_key=home)
    assert browser_vault_tool._eval_js_secret("task", SECRET)["success"] is True
    assert len(fake.calls) == 1 and fake.calls[0][1] is True
