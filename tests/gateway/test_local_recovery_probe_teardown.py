"""The recovery probe's daemon teardown kills a nested process tree under the live-system guard.

A daemon's worker that has its own children must not be killed before them: its children are
then reparented to init, outside the test's process subtree, and the guard refuses the next
kill. That failed the queue runs of switchroom/hermes-agent#352 on several daemon tests.
"""
import subprocess
import sys

import psutil
import pytest

from tests.gateway.fixtures.local_recovery_probe import kill_tree
from tests.waiting import wait_until

# A chain of nested Pythons, each starting the next and then idling; the leaf only idles.
_CHAIN = (
    "import subprocess, sys, time\n"
    "depth = int(sys.argv[1])\n"
    "if depth:\n"
    "    subprocess.Popen([sys.executable, '-c', sys.argv[2], str(depth - 1), sys.argv[2]])\n"
    "time.sleep(600)\n"
)


@pytest.mark.platforms("posix")
@pytest.mark.parametrize("round_", range(5))
def test_a_nested_tree_is_killed_without_tripping_the_guard(round_):
    depth = 4
    root = subprocess.Popen([sys.executable, '-c', _CHAIN, str(depth), _CHAIN])
    try:
        assert wait_until(lambda: len(psutil.Process(root.pid).children(recursive=True)) == depth, timeout=30)
        tree = psutil.Process(root.pid).children(recursive=True)
        kill_tree(root)
        _gone, alive = psutil.wait_procs(tree, timeout=10)
        assert not alive, alive
        assert root.returncode is not None
    finally:
        if root.poll() is None:
            root.kill()
            root.wait(timeout=10)
