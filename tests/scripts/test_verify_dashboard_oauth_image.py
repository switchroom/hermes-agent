"""The image gate script must pass against the checkout's dashboard OAuth provider.

The fork's image build runs this script inside the built image, so a script that needs a
provider method upstream does not ship stops the release chain. It must use the public
``verify_session`` protocol only.
"""
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/verify-dashboard-oauth-image.py"
EXPECTED_CHECKS = {
    "valid_signature_and_claims",
    "scopeless_token_rejected",
    "unknown_key_rejected_as_credential",
    "missing_key_rejected_as_credential",
    "opaque_bearer_rejected_as_credential",
    "wrong_audience_rejected",
    "malformed_jwks_never_accepted",
    "jwks_outage_remains_provider_fault",
}


def test_verify_dashboard_oauth_image_passes(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(ROOT), "HERMES_HOME": str(tmp_path)}
    proc = subprocess.run([sys.executable, str(SCRIPT)],
                          env=env, capture_output=True, text=True, timeout=120, check=False)
    # A failed check prints its JSON verdict; an unexpected exception prints a traceback.
    assert proc.returncode == 0, proc.stdout + proc.stderr[-2000:]
    result = json.loads(proc.stdout.strip().splitlines()[-1])
    assert result["ok"], result
    assert set(result["checks"]) == EXPECTED_CHECKS, result
    assert all(result["checks"].values()), result


def test_gate_script_uses_only_the_public_provider_protocol():
    """Upstream's provider has no ``_verify_jwt``; the gate must not reach for provider privates."""
    source = SCRIPT.read_text(encoding="utf-8")
    assert "verify_session(" in source
    assert "provider()._" not in source
