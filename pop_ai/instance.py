"""The one running popup. A later shortcut signals it instead of starting another."""

from __future__ import annotations

import fcntl
import os
import signal
from pathlib import Path


def lock_path() -> Path | None:
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime:
        return None
    return Path(runtime) / "pop-ai.lock"


def pid_from_lock(text: str) -> int | None:
    """Pid stored by the running popup. Empty or unreadable text has none."""
    try:
        pid = int(text.strip())
    except ValueError:
        return None
    if pid <= 0:
        return None
    return pid


def wake_running() -> bool:
    """Signal the popup that holds the lock. False when no popup is running.

    The lock is not kept. Closing this descriptor releases it when we were
    the ones who acquired it, so the process that will show the window can
    take it afterwards.
    """
    path = lock_path()
    if path is None:
        return False
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.lseek(fd, 0, os.SEEK_SET)
            pid = pid_from_lock(os.read(fd, 64).decode("utf-8", "replace"))
            if pid is None or pid == os.getpid():
                return False
            try:
                os.kill(pid, signal.SIGUSR1)
            except OSError:
                return False
            return True
        return False
    finally:
        os.close(fd)
