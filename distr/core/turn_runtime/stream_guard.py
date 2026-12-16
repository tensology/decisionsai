"""Idempotency and plan-divergence guard for streaming command/tool execution.

Adapted from Freefall's `brain/stream_guard.py` (MIT):
- When actions execute line-by-line while an LLM reply is still streaming, SSE
  reconnects, out-of-order chunks, or provider-failover retries can deliver the
  same text twice or start a different plan mid-turn.
- `StreamGuard` deduplicates repeated chunks by `(attempt, offset)`, buffers
  out-of-order chunks up to `MAX_PENDING`, emits only unseen suffix bytes after
  a retry whose prefix matches already-executed lines, and halts (`diverged`)
  immediately if a retry disagrees with actions that already ran.
"""

from __future__ import annotations

from dataclasses import dataclass

MAX_PENDING = 256


@dataclass(frozen=True)
class StreamDelta:
    """Positioned text chunk from a streaming transport."""

    text: str
    offset: int
    attempt: int = 0

    def __str__(self) -> str:
        return self.text


class StreamGuard:
    def __init__(self) -> None:
        self.text: str = ""
        self.attempt: int = 0
        self._got: str = ""
        self._pending: dict[int, str] = {}
        self.repeats: int = 0
        self.reordered: int = 0
        self.restarts: int = 0
        self.diverged: str | None = None

    @property
    def missing(self) -> int:
        return len(self._pending)

    def feed(self, chunk: str | StreamDelta) -> str:
        """Return only newly verified contiguous text beyond what was already emitted."""
        if self.diverged is not None:
            return ""
        if not isinstance(chunk, StreamDelta):
            self._got += str(chunk)
            return self._emit()

        if chunk.attempt < self.attempt:
            self.repeats += 1
            return ""
        if chunk.attempt > self.attempt:
            self.attempt = chunk.attempt
            self.restarts += 1
            self._got = ""
            self._pending.clear()

        offset, s = chunk.offset, chunk.text
        if offset < 0:
            return self._stop("chunk has negative offset")
        end = offset + len(s)
        have = len(self._got)

        if end <= have:
            if self._got[offset:end] != s:
                return self._stop("conflicting text received for same stream offset")
            self.repeats += 1
            return ""

        if offset > have:
            if self._pending.get(offset, s) != s:
                return self._stop("conflicting out-of-order text at same offset")
            if offset in self._pending:
                self.repeats += 1
                return ""
            if len(self._pending) >= MAX_PENDING:
                return self._stop("too many out-of-order stream chunks")
            self._pending[offset] = s
            self.reordered += 1
            return ""

        if self._got[offset:] != s[: have - offset]:
            return self._stop("overlapping chunk disagrees with prior stream text")
        self._got += s[have - offset :]
        self._drain()
        return self._emit()

    def _drain(self) -> None:
        while self._pending:
            have = len(self._got)
            ready = [o for o in self._pending if o <= have]
            if not ready:
                return
            for o in sorted(ready):
                s = self._pending.pop(o)
                if o + len(s) <= len(self._got):
                    if self._got[o : o + len(s)] != s:
                        self._stop("conflicting buffered chunk at same offset")
                        return
                    continue
                if self._got[o:] != s[: len(self._got) - o]:
                    self._stop("overlapping buffered chunk disagrees with stream")
                    return
                self._got += s[len(self._got) - o :]

    def _emit(self) -> str:
        if self.diverged is not None:
            return ""
        emitted_len = len(self.text)
        if len(self._got) <= emitted_len:
            if self.text[: len(self._got)] != self._got:
                return self._stop("retried stream diverged from lines that already executed")
            return ""
        if self._got[:emitted_len] != self.text:
            return self._stop("retried stream diverged from lines that already executed")
        new_suffix = self._got[emitted_len:]
        self.text = self._got
        return new_suffix

    def _stop(self, reason: str) -> str:
        self.diverged = reason
        self._pending.clear()
        return ""
