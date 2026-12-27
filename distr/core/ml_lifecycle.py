"""Idle auto-unload lifecycle for heavy local ML models (Whisper, embeddings, TTS).

Keeps resident RAM/VRAM low when voice or semantic search is idle by unloading
registered model weights after ``DECISIONS_ML_IDLE_UNLOAD_SECONDS`` (default
600s; set to ``0`` to disable). Models reload lazily on the next request.
"""

from __future__ import annotations

import gc
import logging
import os
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

logger = logging.getLogger(__name__)

DEFAULT_ML_IDLE_UNLOAD_SECONDS = 600.0


def ml_idle_unload_seconds(default: float = DEFAULT_ML_IDLE_UNLOAD_SECONDS) -> float:
    """Return configured idle unload timeout in seconds (0 disables auto-unload)."""
    raw = os.environ.get("DECISIONS_ML_IDLE_UNLOAD_SECONDS")
    if raw is None or not raw.strip():
        return float(default)
    try:
        value = float(raw.strip())
    except ValueError:
        return float(default)
    return max(0.0, value)


def _release_backend_caches() -> None:
    """Run cyclic GC and clear GPU/MPS allocator caches only if torch is already loaded."""
    gc.collect()
    torch_mod = sys.modules.get("torch")
    if torch_mod is None:
        return
    try:
        mps = getattr(torch_mod, "mps", None)
        if mps is not None and callable(getattr(mps, "empty_cache", None)):
            if callable(getattr(mps, "is_available", None)) and mps.is_available():
                mps.empty_cache()
    except Exception:
        pass
    try:
        cuda = getattr(torch_mod, "cuda", None)
        if cuda is not None and callable(getattr(cuda, "empty_cache", None)):
            if callable(getattr(cuda, "is_available", None)) and cuda.is_available():
                cuda.empty_cache()
    except Exception:
        pass


@dataclass
class _ManagedModel:
    name: str
    unload_fn: Callable[[], Any]
    idle_seconds: float | None
    last_used: float
    loaded: bool = True
    unload_count: int = 0


class IdleModelReaper:
    """Tracks last-use timestamps of local ML weights and unloads idle models."""

    def __init__(self, *, check_interval_s: float = 30.0) -> None:
        self._lock = threading.RLock()
        self._models: dict[str, _ManagedModel] = {}
        self._check_interval_s = max(0.05, float(check_interval_s))
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._total_unloads = 0

    def _ensure_thread_started(self) -> None:
        if os.environ.get("PYTEST_CURRENT_TEST"):
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop,
            name="IdleModelReaper",
            daemon=True,
        )
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop_event.wait(self._check_interval_s):
            try:
                self.reap_idle()
            except Exception:
                logger.debug("IdleModelReaper sweep failed", exc_info=True)

    def register(
        self,
        name: str,
        unload_fn: Callable[[], Any],
        *,
        idle_seconds: float | None = None,
    ) -> None:
        now = time.monotonic()
        with self._lock:
            existing = self._models.get(name)
            count = existing.unload_count if existing else 0
            self._models[name] = _ManagedModel(
                name=name,
                unload_fn=unload_fn,
                idle_seconds=idle_seconds,
                last_used=now,
                loaded=True,
                unload_count=count,
            )
            self._ensure_thread_started()

    def touch(self, name: str) -> None:
        now = time.monotonic()
        with self._lock:
            entry = self._models.get(name)
            if entry is not None:
                entry.last_used = now
                entry.loaded = True

    def unregister(self, name: str) -> None:
        with self._lock:
            self._models.pop(name, None)

    def reap_idle(self, *, now: float | None = None) -> list[str]:
        """Unload all registered models idle longer than their timeout."""
        global_timeout = ml_idle_unload_seconds()
        current = float(now if now is not None else time.monotonic())
        to_unload: list[_ManagedModel] = []

        with self._lock:
            for entry in self._models.values():
                if not entry.loaded:
                    continue
                timeout = entry.idle_seconds if entry.idle_seconds is not None else global_timeout
                if timeout <= 0:
                    continue
                if (current - entry.last_used) >= timeout:
                    to_unload.append(entry)

        unloaded: list[str] = []
        for entry in to_unload:
            try:
                entry.unload_fn()
                with self._lock:
                    entry.loaded = False
                    entry.unload_count += 1
                    self._total_unloads += 1
                unloaded.append(entry.name)
                logger.info("IdleModelReaper: unloaded idle ML model '%s'", entry.name)
            except Exception:
                logger.debug("IdleModelReaper: failed to unload '%s'", entry.name, exc_info=True)

        if unloaded:
            _release_backend_caches()
        return unloaded

    def stats(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            return {
                "default_idle_seconds": ml_idle_unload_seconds(),
                "total_unloads": self._total_unloads,
                "models": {
                    name: {
                        "loaded": entry.loaded,
                        "idle_for_s": round(max(0.0, now - entry.last_used), 2),
                        "unload_count": entry.unload_count,
                    }
                    for name, entry in self._models.items()
                },
            }

    def stop(self) -> None:
        self._stop_event.set()


_REAPER: IdleModelReaper | None = None
_REAPER_LOCK = threading.Lock()


def get_idle_model_reaper() -> IdleModelReaper:
    global _REAPER
    if _REAPER is None:
        with _REAPER_LOCK:
            if _REAPER is None:
                _REAPER = IdleModelReaper()
    return _REAPER
