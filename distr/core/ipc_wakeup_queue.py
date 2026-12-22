"""Cross-process event queue exposing level-triggered OS pipe wakeup for Qt QSocketNotifier (WS-2.5).

Replaces 50 ms (20 Hz) ``QTimer`` polling on ``agent_event_queue`` by watching
the underlying ``multiprocessing.Queue`` reader pipe file descriptor directly via
``QSocketNotifier``. Because readability fires at the exact microsecond pickled
bytes arrive in the kernel pipe (after ``Queue._feed`` flushes):
1. ``get_nowait()`` never races ahead of ``Queue._feed``.
2. When ``check_agent_events()`` yields after its 8 ms per-frame budget with
   items still remaining, level-triggered readability automatically schedules the
   next Qt event-loop drain immediately after painting.
3. At idle (empty pipe), zero timer or socket wakeups occur.
"""

from __future__ import annotations

import multiprocessing
from typing import Any


class NotifyingEventQueue:
    """Drop-in ``multiprocessing.Queue`` wrapper exposing ``wake_read_fd()`` for ``QSocketNotifier``."""

    def __init__(self, mp_context: Any = None) -> None:
        ctx = mp_context if mp_context is not None else multiprocessing.get_context("spawn")
        self._queue = ctx.Queue()

    def __getstate__(self) -> dict[str, Any]:
        return {"_queue": self._queue}

    def __setstate__(self, state: dict[str, Any]) -> None:
        self._queue = state["_queue"]

    def wake_read_fd(self) -> int | None:
        """Return the underlying kernel pipe read FD for ``QSocketNotifier``."""
        reader = getattr(self._queue, "_reader", None)
        if reader is None:
            return None
        try:
            return int(reader.fileno())
        except (OSError, ValueError, TypeError):
            return None

    def drain_wakeup_bytes(self) -> int:
        """No-op hook retained for caller symmetry; ``get_nowait()`` drains ``_reader`` directly."""
        return 0

    def put(self, obj: Any, block: bool = True, timeout: float | None = None) -> None:
        self._queue.put(obj, block=block, timeout=timeout)

    def put_nowait(self, obj: Any) -> None:
        self._queue.put_nowait(obj)

    def get(self, block: bool = True, timeout: float | None = None) -> Any:
        return self._queue.get(block=block, timeout=timeout)

    def get_nowait(self) -> Any:
        return self._queue.get_nowait()

    def empty(self) -> bool:
        return self._queue.empty()

    def full(self) -> bool:
        return self._queue.full()

    def qsize(self) -> int:
        return self._queue.qsize()

    def close(self) -> None:
        try:
            self._queue.close()
        except Exception:
            pass

    def join_thread(self) -> None:
        self._queue.join_thread()

    def cancel_join_thread(self) -> None:
        self._queue.cancel_join_thread()
