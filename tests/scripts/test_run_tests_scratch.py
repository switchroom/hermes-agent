"""Fork-only: scripts/fork_run_tests_parallel.py keeps an explicit scratch root inside its own subtree."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest

from scripts import fork_run_tests_parallel as fork
from scripts import run_tests_parallel as runner

WRAPPER = Path(fork.__file__)


class ScratchRootTests(unittest.TestCase):
    def test_override_is_scoped_and_cleanup_preserves_siblings(self):
        with tempfile.TemporaryDirectory() as base:
            root = Path(fork.scratch_root(base))
            self.assertEqual(root.parent, Path(base))
            self.assertTrue(root.name.startswith("hermes-pytest"))
            sibling = Path(base) / "unrelated"
            sibling.mkdir()
            stale = root / "r-stale"
            stale.mkdir()
            old = 1
            os.utime(sibling, (old, old))
            os.utime(stale, (old, old))
            runner._sweep_killed_run_roots(str(root))
            self.assertTrue(sibling.is_dir())
            self.assertFalse(stale.exists())

    def test_option_is_taken_from_the_runner_arguments_only(self):
        self.assertEqual(fork._take_scratch_root(["-j", "1", "--scratch-root", "/x", "tests"]),
                         ("/x", ["-j", "1", "tests"]))
        self.assertEqual(fork._take_scratch_root(["--scratch-root=/x", "tests"]), ("/x", ["tests"]))
        # After a literal --, the token is pytest's.
        argv = ["tests", "--", "--scratch-root", "/x"]
        self.assertEqual(fork._take_scratch_root(argv), (None, argv))

    def test_cli_passes_override_to_real_child_and_cleans_attempt(self):
        with tempfile.TemporaryDirectory() as base:
            base = Path(base)
            probe = base / "test_probe.py"
            receipt = base / "receipt"
            probe.write_text(
                "import os\nfrom pathlib import Path\n"
                "def test_location():\n"
                f"    Path({str(receipt)!r}).write_text(os.environ['TMPDIR'])\n"
                "    assert os.environ['TMPDIR'] == os.environ['PYTEST_DEBUG_TEMPROOT']\n"
            )
            result = subprocess.run(
                [sys.executable, str(WRAPPER), "--scratch-root", str(base),
                 "--files", str(probe), "-j", "1", "--file-retries", "0", "-q"],
                capture_output=True, text=True, timeout=60, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            attempt = Path(receipt.read_text())
            self.assertEqual(attempt.parent.parent, base)
            self.assertTrue(attempt.name.startswith("r-"))
            self.assertFalse(attempt.exists())
            self.assertTrue(probe.exists())


if __name__ == "__main__":
    unittest.main()
