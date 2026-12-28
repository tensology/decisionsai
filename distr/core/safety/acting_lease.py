"""Single-acting-agent desktop lease (mutex) for concurrent DecisionsAI surfaces.

Prevents simultaneous cursor/keyboard collisions across live voice, Development
threads, background workflows, automations, and Telegram/WhatsApp remote tasks.
Adapted and extended from Freefall 0.3.0's ``safety/acting.py`` (MIT).
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import threading
import time
import uuid
from typing import Any, Iterator


class ActingLeaseError(RuntimeError):
    """Raised when another agent already holds exclusive desktop input control."""


@dataclass(frozen=True)
class LeaseHolder:
    token: str
    owner: str
    task_label: str
    acquired_at: float
    expires_at: float | None = None
    window_pin: Any = None


class DesktopActingLease:
    """Exclusive, re-entrant-safe lease for physical desktop acting control."""

    def __init__(self, *, default_ttl_s: float = 300.0) -> None:
        self._lock = threading.Lock()
        self._holder: LeaseHolder | None = None
        self._default_ttl_s = max(1.0, float(default_ttl_s))

    def _evict_if_expired_locked(self, now: float) -> None:
        if self._holder is not None and self._holder.expires_at is not None and now >= self._holder.expires_at:
            self._holder = None

    def current_holder(self) -> LeaseHolder | None:
        with self._lock:
            self._evict_if_expired_locked(time.monotonic())
            return self._holder

    def acquire(
        self,
        owner: str,
        *,
        task_label: str = "",
        ttl_s: float | None = None,
        window_pin: Any = None,
    ) -> LeaseHolder:
        """Acquire exclusive desktop acting control or raise ``ActingLeaseError``."""
        owner_clean = (owner or "").strip() or "unknown"
        now = time.monotonic()
        duration = self._default_ttl_s if ttl_s is None else max(0.5, float(ttl_s))
        with self._lock:
            self._evict_if_expired_locked(now)
            if self._holder is not None and self._holder.owner != owner_clean:
                raise ActingLeaseError(
                    f"Desktop control is already held by {self._holder.owner!r}"
                    + (f" ({self._holder.task_label})" if self._holder.task_label else "")
                )
            holder = LeaseHolder(
                token=uuid.uuid4().hex,
                owner=owner_clean,
                task_label=(task_label or "").strip()[:120],
                acquired_at=now,
                expires_at=now + duration,
                window_pin=window_pin,
            )
            self._holder = holder
            return holder

    def renew(self, token: str, *, ttl_s: float | None = None) -> bool:
        now = time.monotonic()
        duration = self._default_ttl_s if ttl_s is None else max(0.5, float(ttl_s))
        with self._lock:
            self._evict_if_expired_locked(now)
            if self._holder is None or self._holder.token != token:
                return False
            self._holder = LeaseHolder(
                token=self._holder.token,
                owner=self._holder.owner,
                task_label=self._holder.task_label,
                acquired_at=self._holder.acquired_at,
                expires_at=now + duration,
            )
            return True

    def release(self, token: str) -> bool:
        with self._lock:
            if self._holder is None or self._holder.token != token:
                return False
            self._holder = None
            return True

    def force_release(self, *, reason: str = "killswitch") -> LeaseHolder | None:
        """Unconditionally release the lease (e.g. Esc-twice killswitch or mouse yield)."""
        with self._lock:
            prev = self._holder
            self._holder = None
            return prev

    @contextmanager
    def hold(self, owner: str, *, task_label: str = "", ttl_s: float | None = None) -> Iterator[LeaseHolder]:
        holder = self.acquire(owner, task_label=task_label, ttl_s=ttl_s)
        try:
            yield holder
        finally:
            self.release(holder.token)


desktop_acting_lease = DesktopActingLease()
