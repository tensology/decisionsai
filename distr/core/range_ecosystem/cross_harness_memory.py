"""Phase 5.4 — Cross-Harness Shared Memory Bridge.

Unifies local project harness memory (``.decisions/harness/library/shared_memory.jsonl``)
with MemPalace-compatible wing/room metadata so DecisionsAI Desktop, Codex,
Claude Code, Cursor, and Gemini CLI share one privacy-safe, secret-redacted
local experience store.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

SECRET_PATTERNS = [
    re.compile(r"\b(sk-[A-Za-z0-9_-]{16,})\b"),
    re.compile(r"\b(ghp_[A-Za-z0-9]{20,})\b"),
    re.compile(r"\b(AIza[0-9A-Za-z_-]{20,})\b"),
    re.compile(r"(?i)(api[_-]?key|secret|token|password)\s*[:=]\s*['\"]?([A-Za-z0-9._-]{10,})['\"]?"),
]


def redact_secrets(text: str) -> str:
    """Strip token/API-key patterns before persisting any cross-harness memory."""
    cleaned = text or ""
    for pat in SECRET_PATTERNS:
        cleaned = pat.sub("[REDACTED]", cleaned)
    return cleaned


class CrossHarnessMemoryBridge:
    """Local JSONL shared memory store with deduplication and secret redaction."""

    def __init__(self, store_path: Path | str):
        self.store_path = Path(store_path)

    def _fingerprint(self, wing: str, room: str, content: str) -> str:
        raw = f"{wing.strip().lower()}::{room.strip().lower()}::{content.strip()}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def load_entries(self) -> list[dict[str, Any]]:
        if not self.store_path.exists():
            return []
        out: list[dict[str, Any]] = []
        for line in self.store_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out

    def record(
        self,
        *,
        wing: str,
        room: str,
        content: str,
        source_harness: str,
        tags: list[str] | None = None,
    ) -> dict[str, Any]:
        safe_content = redact_secrets(content).strip()
        fp = self._fingerprint(wing, room, safe_content)
        existing = self.load_entries()
        for entry in existing:
            if entry.get("fingerprint") == fp:
                return {"written": False, "duplicate": True, "entry": entry}

        entry = {
            "fingerprint": fp,
            "wing": wing.strip().lower(),
            "room": room.strip().lower(),
            "content": safe_content,
            "source_harness": source_harness.strip(),
            "tags": list(tags or []),
            "ts": int(time.time()),
        }
        self.store_path.parent.mkdir(parents=True, exist_ok=True)
        with self.store_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
        return {"written": True, "duplicate": False, "entry": entry}

    def search(self, query: str, *, wing: str | None = None, limit: int = 10) -> list[dict[str, Any]]:
        q_terms = [t for t in re.split(r"\W+", (query or "").lower()) if len(t) >= 2]
        wing_norm = wing.strip().lower() if wing else None
        scored: list[tuple[int, dict[str, Any]]] = []
        for entry in self.load_entries():
            if wing_norm and entry.get("wing") != wing_norm:
                continue
            hay = f"{entry.get('room', '')} {entry.get('content', '')} {' '.join(entry.get('tags', []))}".lower()
            score = sum(1 for t in q_terms if t in hay)
            if not q_terms or score > 0:
                scored.append((score, entry))
        scored.sort(key=lambda pair: (pair[0], pair[1].get("ts", 0)), reverse=True)
        return [item for _, item in scored[:limit]]
