"""Fork-only: dashboard basic-auth companions are in the terminal env blocklist."""

from terminal_backends.local_env_policy import _HERMES_PROVIDER_ENV_BLOCKLIST

_FORK_BLOCKED = (
    "HERMES_DASHBOARD_BASIC_AUTH_USERNAME",
    "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD_HASH",
    "HERMES_DASHBOARD_BASIC_AUTH_TTL_SECONDS",
)


def test_dashboard_basic_auth_companions_are_blocklisted():
    assert set(_FORK_BLOCKED) <= set(_HERMES_PROVIDER_ENV_BLOCKLIST)
