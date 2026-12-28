"""Speculative Context Prefetcher during live speech (partial STT).

Inspired by CPU branch prediction / speculative execution: while the user is
still speaking (voice turns only by default), runs cheap, zero-side-effect
prefetchers (Flight Envelope classification + Live Skill Linking + optional
memory lookup) on the partial transcript so end-of-turn planning is already
warm in RAM. If the user pivots mid-sentence (<60% token overlap), the
speculative branch is flushed cleanly at zero cost.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import threading
import time
from typing import Callable, Optional

from distr.core.agent.flight_envelope import FlightDecision, classify_flight_envelope
from distr.core.agent.live_skill_linker import LinkedSkill, link_skills_for_turn

_WORD_RE = re.compile(r"[a-z0-9]{2,}")


def _token_set(text: str) -> set[str]:
    return set(_WORD_RE.findall((text or "").lower()))


def _overlap_ratio(partial_tokens: set[str], final_tokens: set[str]) -> float:
    if not partial_tokens or not final_tokens:
        return 0.0
    shared = len(partial_tokens & final_tokens)
    return shared / max(1, min(len(partial_tokens), len(final_tokens)))


@dataclass(frozen=True)
class WarmPrefetchPacket:
    """Speculatively computed pre-turn context ready for immediate consumption."""

    session_id: str
    partial_text: str
    tokens: frozenset[str]
    flight: FlightDecision
    linked_skills: tuple[LinkedSkill, ...]
    memory_hint: str
    created_monotonic: float


class SpeculativePrefetcher:
    """Thread-safe debounced partial-STT prefetcher with branch-mispredict flush."""

    def __init__(
        self,
        *,
        min_words: int = 4,
        debounce_sec: float = 0.25,
        ttl_sec: float = 15.0,
        min_overlap: float = 0.60,
    ) -> None:
        self._min_words = max(2, int(min_words))
        self._debounce_sec = max(0.0, float(debounce_sec))
        self._ttl_sec = max(1.0, float(ttl_sec))
        self._min_overlap = float(min_overlap)
        self._lock = threading.RLock()
        self._packets: dict[str, WarmPrefetchPacket] = {}
        self._last_prefetch_ts: dict[str, float] = {}
        self.hits: int = 0
        self.flushes: int = 0

    def on_partial_transcript(
        self,
        session_id: str | int,
        partial_text: str,
        *,
        is_voice: bool = True,
        memory_lookup: Optional[Callable[[str], str]] = None,
        now_monotonic: float | None = None,
    ) -> Optional[WarmPrefetchPacket]:
        """Speculatively prefetch context for a partial voice transcript."""
        if not is_voice:
            return None
        cleaned = (partial_text or "").strip()
        words = cleaned.split()
        if len(words) < self._min_words:
            return None

        key = str(session_id or "default")
        now = time.monotonic() if now_monotonic is None else float(now_monotonic)
        with self._lock:
            last_ts = self._last_prefetch_ts.get(key, 0.0)
            if last_ts and (now - last_ts) < self._debounce_sec:
                return self._packets.get(key)
            self._last_prefetch_ts[key] = now

        flight = classify_flight_envelope(cleaned, is_voice=True)
        skills = tuple(link_skills_for_turn(cleaned, max_skills=2))
        mem_hint = ""
        if callable(memory_lookup):
            try:
                mem_hint = str(memory_lookup(cleaned) or "").strip()[:400]
            except Exception:
                mem_hint = ""

        packet = WarmPrefetchPacket(
            session_id=key,
            partial_text=cleaned,
            tokens=frozenset(_token_set(cleaned)),
            flight=flight,
            linked_skills=skills,
            memory_hint=mem_hint,
            created_monotonic=now,
        )
        with self._lock:
            self._packets[key] = packet
        return packet

    def consume_warm_context(
        self,
        session_id: str | int,
        final_text: str,
        *,
        now_monotonic: float | None = None,
    ) -> Optional[WarmPrefetchPacket]:
        """Consume the warm packet if fresh and aligned with ``final_text``; else flush."""
        key = str(session_id or "default")
        now = time.monotonic() if now_monotonic is None else float(now_monotonic)
        with self._lock:
            packet = self._packets.pop(key, None)
            self._last_prefetch_ts.pop(key, None)
            if packet is None:
                return None
            if (now - packet.created_monotonic) > self._ttl_sec:
                self.flushes += 1
                return None
            overlap = _overlap_ratio(set(packet.tokens), _token_set(final_text))
            if overlap < self._min_overlap:
                self.flushes += 1
                return None
            self.hits += 1
            return packet

    def clear(self, session_id: str | int) -> None:
        key = str(session_id or "default")
        with self._lock:
            self._packets.pop(key, None)
            self._last_prefetch_ts.pop(key, None)


_DEFAULT_PREFETCHER: SpeculativePrefetcher | None = None
_PREFETCHER_LOCK = threading.Lock()


def get_speculative_prefetcher() -> SpeculativePrefetcher:
    global _DEFAULT_PREFETCHER
    if _DEFAULT_PREFETCHER is None:
        with _PREFETCHER_LOCK:
            if _DEFAULT_PREFETCHER is None:
                _DEFAULT_PREFETCHER = SpeculativePrefetcher()
    return _DEFAULT_PREFETCHER
