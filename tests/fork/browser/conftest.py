"""Fork-only fixtures for tests/fork/browser/.

Moved fork tests lose the conftest of the Nous folder they came from, so this module re-registers its autouse
isolation fixtures and the two Nous fixtures the moved tests parametrize on.
"""

from tests.browser.conftest import (
    _clear_web_result_cache,
    _materialize_mcp_sdk_symbols,
    _no_chromium_download,
    _no_host_bot_desktop_autostart,
    _no_host_browser_use_cli,
    _no_shared_temp_socket_dirs,
)
from tests.browser.test_bot_desktop_browser import chromium_process
from tests.tools.test_browser_vault_page_backend import page
