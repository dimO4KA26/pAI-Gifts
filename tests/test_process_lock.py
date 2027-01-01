"""Real OS locks, including process exit; no Telegram or network."""

import os
import subprocess
import sys

import pytest

from bot.process_lock import ProcessAlreadyRunning, ProcessLock


def test_same_database_excluded_but_different_database_allowed(tmp_path):
    path = tmp_path / "data" / "bot.db.lock"
    with ProcessLock(path):
        with pytest.raises(ProcessAlreadyRunning):
            with ProcessLock(path):
                pytest.fail("second owner entered")
        with ProcessLock(tmp_path / "other.db.lock"):
            pass
    assert path.is_file()  # never unlink an inode that a waiter might hold
    with ProcessLock(path):
        pass


def test_exception_releases_lock(tmp_path):
    path = tmp_path / "bot.db.lock"
    with pytest.raises(RuntimeError, match="startup failed"):
        with ProcessLock(path):
            raise RuntimeError("startup failed")
    with ProcessLock(path):
        pass


def test_process_exit_releases_lock_without_stale_pid_cleanup(tmp_path):
    path = tmp_path / "bot.db.lock"
    code = """
import sys
from pathlib import Path
from bot.process_lock import ProcessLock
with ProcessLock(Path(sys.argv[1])):
    print('locked', flush=True)
    sys.stdin.read()
"""
    child = subprocess.Popen(
        [sys.executable, "-c", code, str(path)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, env=os.environ.copy(),
    )
    try:
        assert child.stdout.readline().strip() == "locked"
        with pytest.raises(ProcessAlreadyRunning):
            with ProcessLock(path):
                pytest.fail("another process owns the lock")
        child.kill()
        child.wait(timeout=5)
        assert path.exists()
        with ProcessLock(path):
            pass
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=5)
