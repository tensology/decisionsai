"""H8: OS-level non-blocking single-instance file lock for DecisionsAI.

Adapted from vnx-orchestration/scripts/lib/python_singleton.py (MIT License,
Copyright (c) 2026 Vincent van Deth).

Key safety modification (Multica cmd_daemon_profile_lock_unix.go pattern):
- Never unlink the lock file on exit. Unlinking while a contender already holds
  an open fd to the old inode allows two processes to lock two different files.
  The OS automatically releases flock() when the process exits or crashes.
"""
from __future__ import annotations

import atexit
import os
from pathlib import Path
from typing import Callable, Optional, TextIO

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]


def acquire_single_instance_lock(
    name: str,
    run_dir: str | Path,
    *,
    activate_file: str | None = None,
    log: Optional[Callable[[str], None]] = None,
) -> Optional[TextIO]:
    """Acquire an exclusive non-blocking OS flock for *name*.

    Returns the open lock handle if acquired; otherwise touches *activate_file*
    (when provided) and returns None so the second instance exits cleanly.
    """
    base = Path(run_dir).expanduser()
    base.mkdir(parents=True, exist_ok=True)
    lock_path = base / f"{name}.lock"
    pid_path = base / f"{name}.pid"

    lock_handle = lock_path.open("a+", encoding="utf-8")
    if fcntl is not None:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            try:
                existing_pid = pid_path.read_text(encoding="utf-8").strip()
            except OSError:
                existing_pid = "unknown"
            if log:
                log(f"[SINGLETON] {name} already running (PID: {existing_pid})")
            lock_handle.close()
            if activate_file:
                try:
                    (base / activate_file).touch(exist_ok=True)
                except OSError:
                    pass
            return None

    try:
        pid_path.write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass
    if log:
        log(f"[SINGLETON] Lock acquired for {name} (PID: {os.getpid()})")

    atexit.register(release_single_instance_lock, lock_handle)
    return lock_handle


def release_single_instance_lock(lock_handle: Optional[TextIO]) -> None:
    """Release the OS flock without deleting the lock file on disk."""
    if lock_handle is None or lock_handle.closed:
        return
    if fcntl is not None:
        try:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
        except (OSError, ValueError):
            pass
    try:
        lock_handle.close()
    except (OSError, ValueError):
        pass
