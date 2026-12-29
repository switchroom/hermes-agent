"""The translation fixture must never let a test stage files in a live folder."""

import pytest


def test_translation_fixture_refuses_non_scratch_staging(absent_container_host_paths, tmp_path):
    from hermes_cli.web_routers import files

    with pytest.raises(AssertionError):
        files.tempfile.mkstemp(dir=str(tmp_path.parent))
