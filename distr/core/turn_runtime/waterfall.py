"""Per-turn latency waterfall & KV-cache hit telemetry (Phase 0).

Records monotonic stage timings across input onset, speculative prefetch,
context compilation, LLM Time-To-First-Token (TTFT), parallel tool waves,
and TTS first-audio emission, alongside prompt KV-cache hit metrics and
settings snapshot hit ratios.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
import threading
import time
from typing import Any, Callable


@dataclass
class ToolWaveMetric:
    wave_index: int
    tool_names: tuple[str, ...]
    parallel: bool
    duration_ms: float


@dataclass
class TurnWaterfall:
    chat_id: int | str | None = None
    provider: str = ""
    model: str = ""
    surface: str = "desktop"
    clock: Callable[[], float] = field(default=time.perf_counter, repr=False)

    # Raw monotonic timestamps (seconds)
    t_input_onset: float | None = None
    t_spec_prefetch_done: float | None = None
    t_submitted: float | None = None
    t_context_ready: float | None = None
    t_llm_request_sent: float | None = None
    t_llm_first_token: float | None = None
    t_tts_first_audio: float | None = None
    t_finished: float | None = None

    # Tool execution waves
    tool_waves: list[ToolWaveMetric] = field(default_factory=list)

    # KV-cache & tool prefix stability
    prefix_sha256: str = ""
    prefix_matched_previous_turn: bool | None = None
    frozen_tool_count: int = 0
    hinted_domain_tool_count: int = 0

    # Provider-reported token usage (when emitted by Anthropic / OpenAI / OpenRouter)
    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_creation_tokens: int = 0
    output_tokens: int = 0

    def mark_input_onset(self, ts: float | None = None) -> None:
        self.t_input_onset = self.clock() if ts is None else ts

    def mark_spec_prefetch_done(self, ts: float | None = None) -> None:
        self.t_spec_prefetch_done = self.clock() if ts is None else ts

    def mark_submitted(self, ts: float | None = None) -> None:
        now = self.clock() if ts is None else ts
        self.t_submitted = now
        if self.t_input_onset is None:
            self.t_input_onset = now

    def mark_context_ready(self, ts: float | None = None) -> None:
        self.t_context_ready = self.clock() if ts is None else ts

    def mark_llm_request_sent(self, ts: float | None = None) -> None:
        now = self.clock() if ts is None else ts
        if self.t_llm_request_sent is None:
            self.t_llm_request_sent = now

    def mark_llm_first_token(self, ts: float | None = None) -> None:
        now = self.clock() if ts is None else ts
        if self.t_llm_first_token is None:
            self.t_llm_first_token = now

    def mark_tts_first_audio(self, ts: float | None = None) -> None:
        now = self.clock() if ts is None else ts
        if self.t_tts_first_audio is None:
            self.t_tts_first_audio = now

    def record_tool_wave(
        self,
        tool_names: list[str] | tuple[str, ...],
        *,
        parallel: bool,
        duration_ms: float,
    ) -> None:
        self.tool_waves.append(
            ToolWaveMetric(
                wave_index=len(self.tool_waves) + 1,
                tool_names=tuple(tool_names),
                parallel=bool(parallel and len(tool_names) > 1),
                duration_ms=round(max(0.0, float(duration_ms)), 3),
            )
        )

    def record_kv_prefix(
        self,
        prefix_sha256: str,
        *,
        frozen_tool_count: int = 0,
        hinted_domain_tool_count: int = 0,
        previous_prefix_sha256: str | None = None,
    ) -> None:
        self.prefix_sha256 = str(prefix_sha256 or "")
        self.frozen_tool_count = int(frozen_tool_count)
        self.hinted_domain_tool_count = int(hinted_domain_tool_count)
        if previous_prefix_sha256:
            self.prefix_matched_previous_turn = bool(
                self.prefix_sha256 and self.prefix_sha256 == previous_prefix_sha256
            )

    def record_provider_usage(
        self,
        *,
        input_tokens: int = 0,
        cache_read_tokens: int = 0,
        cache_creation_tokens: int = 0,
        output_tokens: int = 0,
    ) -> None:
        self.input_tokens += max(0, int(input_tokens or 0))
        self.cache_read_tokens += max(0, int(cache_read_tokens or 0))
        self.cache_creation_tokens += max(0, int(cache_creation_tokens or 0))
        self.output_tokens += max(0, int(output_tokens or 0))

    def finish(self, ts: float | None = None) -> dict[str, Any]:
        if self.t_finished is None:
            self.t_finished = self.clock() if ts is None else ts
        snap = self.to_dict()
        _record_completed_waterfall(snap)
        return snap

    @staticmethod
    def _delta_ms(start: float | None, end: float | None) -> float | None:
        if start is None or end is None:
            return None
        return round(max(0.0, (end - start) * 1000.0), 2)

    @property
    def kv_cache_hit_pct(self) -> float | None:
        total_prompt = self.cache_read_tokens + self.cache_creation_tokens + self.input_tokens
        if self.cache_read_tokens > 0 and total_prompt > 0:
            # Note: OpenAI includes cached_tokens inside prompt_tokens, whereas Anthropic
            # reports input_tokens separately from cache_read_input_tokens. Caller normalizes
            # input_tokens to uncached input tokens so denominator is exact.
            return round((self.cache_read_tokens / total_prompt) * 100.0, 1)
        if self.prefix_matched_previous_turn is True:
            return 100.0
        if self.prefix_matched_previous_turn is False:
            return 0.0
        return None

    def to_dict(self) -> dict[str, Any]:
        tool_total_ms = round(sum(w.duration_ms for w in self.tool_waves), 2)
        parallel_tool_calls = sum(len(w.tool_names) for w in self.tool_waves if w.parallel)
        total_tool_calls = sum(len(w.tool_names) for w in self.tool_waves)
        return {
            "chat_id": self.chat_id,
            "provider": self.provider,
            "model": self.model,
            "surface": self.surface,
            "context_build_ms": self._delta_ms(self.t_submitted, self.t_context_ready),
            "llm_ttft_ms": self._delta_ms(self.t_llm_request_sent, self.t_llm_first_token),
            "submit_to_ttft_ms": self._delta_ms(self.t_submitted, self.t_llm_first_token),
            "submit_to_first_audio_ms": self._delta_ms(self.t_submitted, self.t_tts_first_audio),
            "tool_exec_ms": tool_total_ms,
            "tool_waves": [
                {
                    "wave": w.wave_index,
                    "tools": list(w.tool_names),
                    "parallel": w.parallel,
                    "duration_ms": w.duration_ms,
                }
                for w in self.tool_waves
            ],
            "total_tool_calls": total_tool_calls,
            "parallel_tool_calls": parallel_tool_calls,
            "total_turn_ms": self._delta_ms(self.t_submitted, self.t_finished),
            "prefix_sha256": self.prefix_sha256,
            "prefix_matched_previous_turn": self.prefix_matched_previous_turn,
            "frozen_tool_count": self.frozen_tool_count,
            "hinted_domain_tool_count": self.hinted_domain_tool_count,
            "input_tokens": self.input_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_creation_tokens": self.cache_creation_tokens,
            "output_tokens": self.output_tokens,
            "kv_cache_hit_pct": self.kv_cache_hit_pct,
        }

    def format_pill(self) -> str:
        snap = self.to_dict()
        parts: list[str] = []
        if snap["llm_ttft_ms"] is not None:
            parts.append(f"TTFT {snap['llm_ttft_ms']:.0f}ms")
        if snap["kv_cache_hit_pct"] is not None:
            parts.append(f"KV {snap['kv_cache_hit_pct']:.0f}%")
        if snap["total_tool_calls"] > 0:
            par_note = (
                f" ({snap['parallel_tool_calls']}x parallel)"
                if snap["parallel_tool_calls"] > 1
                else ""
            )
            parts.append(f"Tools {snap['tool_exec_ms']:.0f}ms{par_note}")
        if snap["total_turn_ms"] is not None and not parts:
            parts.append(f"Turn {snap['total_turn_ms']:.0f}ms")
        return " | ".join(parts)


_MAX_RECENT_WATERFALLS = 64
_waterfall_lock = threading.Lock()
_recent_waterfalls: deque[dict[str, Any]] = deque(maxlen=_MAX_RECENT_WATERFALLS)
_last_prefix_by_key: dict[tuple[str, str, str], str] = {}


def _record_completed_waterfall(entry: dict[str, Any]) -> None:
    with _waterfall_lock:
        _recent_waterfalls.append(entry)


def remember_and_compare_prefix(
    provider: str,
    model: str,
    chat_key: int | str | None,
    prefix_sha256: str,
) -> tuple[str | None, bool | None]:
    """Track per-session prompt prefix hashes and return (previous_hash, matched)."""
    key = (str(provider or "").lower(), str(model or "").lower(), str(chat_key or "default"))
    with _waterfall_lock:
        prev = _last_prefix_by_key.get(key)
        if prefix_sha256:
            _last_prefix_by_key[key] = prefix_sha256
    if prev is None:
        return None, None
    return prev, bool(prefix_sha256 and prev == prefix_sha256)


def diagnose_waterfall_bottleneck(snapshot: dict[str, Any]) -> dict[str, str] | None:
    """Return a plain-language bottleneck warning if any stage was unusually slow."""
    if not isinstance(snapshot, dict):
        return None
    context_ms = snapshot.get("context_build_ms")
    llm_ttft_ms = snapshot.get("llm_ttft_ms")
    first_audio_ms = snapshot.get("submit_to_first_audio_ms")
    total_ms = snapshot.get("total_turn_ms")

    if isinstance(context_ms, (int, float)) and context_ms >= 500:
        return {
            "stage": "context",
            "severity": "warn",
            "message": f"Context prep took {context_ms / 1000.0:.2f}s before calling the model.",
        }
    if isinstance(llm_ttft_ms, (int, float)) and llm_ttft_ms >= 2500:
        return {
            "stage": "llm",
            "severity": "warn",
            "message": f"Model took {llm_ttft_ms / 1000.0:.1f}s before first token (check reasoning or model speed).",
        }
    if (
        isinstance(first_audio_ms, (int, float))
        and isinstance(llm_ttft_ms, (int, float))
        and (first_audio_ms - llm_ttft_ms) >= 2000
    ):
        tts_wait = (first_audio_ms - llm_ttft_ms) / 1000.0
        return {
            "stage": "tts",
            "severity": "warn",
            "message": f"Voice synthesis took {tts_wait:.1f}s after first token.",
        }
    if isinstance(total_ms, (int, float)) and total_ms >= 8000 and llm_ttft_ms is None:
        return {
            "stage": "turn",
            "severity": "warn",
            "message": f"Turn took {total_ms / 1000.0:.1f}s total.",
        }
    return None


def enrich_waterfall_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Attach a compact Turn X-Ray pill string and bottleneck diagnosis."""
    out = dict(snapshot)
    parts: list[str] = []
    if isinstance(out.get("context_build_ms"), (int, float)):
        parts.append(f"Context {out['context_build_ms'] / 1000.0:.2f}s")
    if isinstance(out.get("llm_ttft_ms"), (int, float)):
        parts.append(f"LLM {out['llm_ttft_ms'] / 1000.0:.2f}s")
    if isinstance(out.get("submit_to_first_audio_ms"), (int, float)):
        parts.append(f"Audio {out['submit_to_first_audio_ms'] / 1000.0:.2f}s")
    elif isinstance(out.get("total_turn_ms"), (int, float)):
        parts.append(f"Total {out['total_turn_ms'] / 1000.0:.2f}s")
    if out.get("output_tokens"):
        parts.append(f"{out['output_tokens']} tok")
    out["xray_pill"] = " | ".join(parts)
    out["bottleneck"] = diagnose_waterfall_bottleneck(out)
    return out


def get_recent_waterfalls(limit: int = 20, *, chat_id: int | str | None = None) -> list[dict[str, Any]]:
    with _waterfall_lock:
        items = list(_recent_waterfalls)
    if chat_id is not None:
        target = str(chat_id)
        items = [item for item in items if str(item.get("chat_id")) == target]
    sliced = items[-max(1, int(limit)) :]
    return [enrich_waterfall_snapshot(item) for item in sliced]


def latest_waterfall() -> dict[str, Any] | None:
    with _waterfall_lock:
        return _recent_waterfalls[-1] if _recent_waterfalls else None


def reset_waterfalls() -> None:
    with _waterfall_lock:
        _recent_waterfalls.clear()
        _last_prefix_by_key.clear()
