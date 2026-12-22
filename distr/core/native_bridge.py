"""Optional Rust/PyO3 ``decisions_native`` bridge with automatic pure-Python fallbacks (Phase 4 / WS-6).

Set ``DECISIONS_DISABLE_NATIVE=1`` to force pure-Python fallback paths (useful for parity testing).
"""

from __future__ import annotations

import os
from typing import Any

_NATIVE_MOD: Any | None = None
_NATIVE_LOADED: bool = False


def get_native():
    """Return the compiled ``decisions_native`` PyO3 module if installed and enabled, else ``None``."""
    global _NATIVE_MOD, _NATIVE_LOADED
    if os.environ.get("DECISIONS_DISABLE_NATIVE", "").strip().lower() in {"1", "true", "yes", "on"}:
        return None
    if not _NATIVE_LOADED:
        try:
            import decisions_native as _dn  # type: ignore[import-not-found]

            _NATIVE_MOD = _dn
        except Exception:
            _NATIVE_MOD = None
        _NATIVE_LOADED = True
    return _NATIVE_MOD


def is_native_available() -> bool:
    return get_native() is not None


class StreamingClauseChunker:
    """Incremental spoken-clause chunker for low-latency streaming TTS.

    Uses ``decisions_native.ClauseChunker`` when compiled, with an equivalent pure-Python fallback.
    """

    def __init__(self, min_words: int = 6, soft_words: int = 9, max_words: int = 18) -> None:
        self._min_words = max(2, int(min_words))
        self._soft_words = max(self._min_words, int(soft_words))
        self._max_words = max(self._soft_words, int(max_words))
        native = get_native()
        self._native_chunker = (
            native.ClauseChunker(self._min_words, self._soft_words, self._max_words)
            if native is not None and hasattr(native, "ClauseChunker")
            else None
        )
        self._buf = ""
        self._in_code_fence = False

    @property
    def using_native(self) -> bool:
        return self._native_chunker is not None

    def reset(self) -> None:
        if self._native_chunker is not None:
            self._native_chunker.reset()
        self._buf = ""
        self._in_code_fence = False

    def push(self, delta: str) -> list[str]:
        if not delta:
            return []
        if self._native_chunker is not None:
            return list(self._native_chunker.push(delta))
        return self._push_python(delta)

    def flush(self) -> str | None:
        if self._native_chunker is not None:
            return self._native_chunker.flush()
        if self._in_code_fence:
            self.reset()
            return None
        rem = self._clean_spoken(self._buf.strip())
        self._buf = ""
        return rem or None

    @staticmethod
    def _clean_spoken(text: str) -> str:
        cleaned = text.replace("*", "").replace("`", "").replace("#", "")
        return " ".join(cleaned.split()).strip()

    def _push_python(self, delta: str) -> list[str]:
        emitted: list[str] = []
        clean_delta = delta.replace("\u2014", "-").replace("\u2015", "-").replace("\u2013", "-")
        self._buf += clean_delta
        while True:
            fence = self._buf.find("```")
            if fence != -1:
                if not self._in_code_fence:
                    before = self._clean_spoken(self._buf[:fence].strip())
                    if before:
                        emitted.append(before)
                    self._buf = self._buf[fence + 3 :]
                    self._in_code_fence = True
                    continue
                self._buf = self._buf[fence + 3 :]
                self._in_code_fence = False
                continue
            if self._in_code_fence:
                break
            split_idx = self._find_split_boundary()
            if split_idx is None:
                break
            head = self._clean_spoken(self._buf[:split_idx].strip())
            self._buf = self._buf[split_idx:].lstrip()
            if head:
                emitted.append(head)
        return emitted

    def _find_split_boundary(self) -> int | None:
        s = self._buf
        n = len(s)
        words = 0
        in_word = False
        last_soft: int | None = None
        for idx, ch in enumerate(s):
            if ch.isspace():
                if in_word:
                    words += 1
                    in_word = False
                if words >= self._max_words:
                    return last_soft if last_soft is not None else idx
                continue
            if not in_word:
                in_word = True
            next_idx = idx + 1
            followed_ws = next_idx < n and s[next_idx].isspace()
            curr_words = words + (1 if in_word else 0)
            if ch in ".!?" and followed_ws and curr_words >= self._min_words:
                return next_idx
            if ch == "\n" and curr_words >= self._min_words:
                return next_idx
            if ch in ",;:" and followed_ws:
                last_soft = next_idx
                if curr_words >= self._soft_words:
                    return next_idx
        return None
