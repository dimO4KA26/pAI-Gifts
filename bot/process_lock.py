"""Nonblocking startup exclusion for processes sharing one SQLite database.

Keep the lock file: unlinking it would allow two different inodes to be locked.
The OS releases ownership on close or process exit, without stale PID handling.
"""

from __future__ import annotations

import errno
import os
from pathlib import Path


class ProcessAlreadyRunning(RuntimeError):
    """Another process owns this database's startup lock."""


class ProcessLock:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._file = None

    def __enter__(self) -> "ProcessLock":
        if self._file is not None:
            raise RuntimeError("process lock is already acquired")
        self._path.parent.mkdir(parents=True, exist_ok=True)
        handle = self._path.open("a+b")
        try:
            if os.name == "nt":
                import msvcrt

                if handle.seek(0, os.SEEK_END) == 0:
                    handle.write(b"\0")
                    handle.flush()
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            handle.close()
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                raise ProcessAlreadyRunning(str(self._path)) from exc
            raise
        except BaseException:
            handle.close()
            raise
        self._file = handle
        return self

    def __exit__(self, *exc) -> None:
        handle, self._file = self._file, None
        if handle is not None:
            handle.close()
