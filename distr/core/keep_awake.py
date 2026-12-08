"""Process-scoped macOS keep-awake assertion for active agent runs."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
import threading
from contextlib import contextmanager
from typing import Any, Callable, Iterator

logger = logging.getLogger(__name__)


class KeepAwakeManager:
    """Reference-counted caffeinate wrapper that prevents idle sleep while runs are active."""

    def __init__(
        self,
        *,
        platform_name: str | None = None,
        which_fn: Callable[[str], str | None] = shutil.which,
        popen_fn: Callable[..., Any] = subprocess.Popen,
    ) -> None:
        self._platform = platform_name or sys.platform
        self._which = which_fn
        self._popen = popen_fn
        self._lock = threading.Lock()
        self._leases: set[str] = set()
        self._proc: Any = None

    def _disabled(self) -> bool:
        return os.environ.get("DECISIONS_DISABLE_KEEP_AWAKE", "").strip().lower() in {"1", "true", "yes"}

    @property
    def active_leases(self) -> int:
        with self._lock:
            return len(self._leases)

    @property
    def is_awake_held(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def acquire(self, lease_id: str) -> bool:
        key = str(lease_id or "default").strip() or "default"
        with self._lock:
            self._leases.add(key)
            if self._proc is not None and self._proc.poll() is None:
                return True
            if self._disabled() or self._platform != "darwin":
                return False
            caffeinate_bin = self._which("caffeinate")
            if not caffeinate_bin:
                return False
            try:
                self._proc = self._popen(
                    [caffeinate_bin, "-i", "-w", str(os.getpid())],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                return True
            except Exception as exc:
                logger.debug("KeepAwakeManager could not start caffeinate: %s", exc)
                self._proc = None
                return False

    def release(self, lease_id: str) -> None:
        key = str(lease_id or "default").strip() or "default"
        with self._lock:
            self._leases.discard(key)
            if self._leases:
                return
            proc = self._proc
            self._proc = None
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

    @contextmanager
    def lease(self, lease_id: str) -> Iterator[bool]:
        held = self.acquire(lease_id)
        try:
            yield held
        finally:
            self.release(lease_id)


_DEFAULT_MANAGER = KeepAwakeManager()


def keep_awake_lease(lease_id: str) -> Iterator[bool]:
    return _DEFAULT_MANAGER.lease(lease_id)


def get_keep_awake_manager() -> KeepAwakeManager:
    return _DEFAULT_MANAGER
