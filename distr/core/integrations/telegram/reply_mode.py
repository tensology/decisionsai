"""Context-aware Telegram reply mode preference (auto mirror, always_voice, always_text).

Default behavior (``auto``):
- Incoming voice note -> reply with a voice note.
- Incoming text -> reply with text.

Sticky overrides (controllable naturally by voice or text):
- ``always_voice``: e.g. "always send me voice notes", "go back to speaking to me in voice notes"
- ``always_text``: e.g. "respond in text", "switch to text replies", "stop sending voice notes"
- ``auto``: e.g. "match my input", "auto reply mode", "reset reply mode"
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import threading
from typing import Literal, Optional

ReplyMode = Literal["auto", "always_voice", "always_text"]
DEFAULT_REPLY_MODE_PATH = Path.home() / ".decisions" / "cache" / "telegram_reply_modes.json"

_ALWAYS_VOICE_RE = re.compile(
    r"(?:always|continuously|only|go\s+back\s+to|switch\s+(?:back\s+)?to|keep)\s+"
    r"(?:respond(?:ing)?|reply(?:ing)?|speak(?:ing)?|talk(?:ing)?|send(?:ing)?)(?:\s+(?:to\s+me|me))?\s+"
    r"(?:in\s+|with\s+)?(?:voice(?:\s+notes?)?|audio)"
    r"|^(?:please\s+)?(?:continuously\s+)?send\s+me\s+voice\s+notes(?:\s+no\s+matter\s+what)?$"
    r"|^(?:voice\s+notes?\s+only|always\s+voice)$",
    re.IGNORECASE,
)

_ALWAYS_TEXT_RE = re.compile(
    r"(?:always|only|switch\s+to|stick\s+to|i\s+want\s+you\s+to)\s+"
    r"(?:respond(?:ing)?|reply(?:ing)?|write|send(?:ing)?)(?:\s+(?:to\s+me|me))?\s+"
    r"(?:in\s+|with\s+)?text(?:\s+only)?"
    r"|(?:stop|no\s+more|don't|do\s+not)\s+(?:sending|replying\s+with|using)\s+voice\s+notes?"
    r"|^(?:text\s+only|always\s+text|respond\s+in\s+text)$",
    re.IGNORECASE,
)

_AUTO_MODE_RE = re.compile(
    r"^(?:auto\s+reply\s+mode|reset\s+reply\s+mode|match\s+my\s+input|auto\s+voice\s+mode)$",
    re.IGNORECASE,
)


def match_reply_mode_command(text: str) -> Optional[ReplyMode]:
    """Detect an explicit user instruction to switch Telegram reply mode."""
    raw = re.sub(r"[.!?,]+$", "", str(text or "").strip())
    if not raw or len(raw) > 160:
        return None
    if _AUTO_MODE_RE.match(raw):
        return "auto"
    if _ALWAYS_TEXT_RE.search(raw):
        return "always_text"
    if _ALWAYS_VOICE_RE.search(raw):
        return "always_voice"
    return None


class TelegramReplyModeStore:
    """Thread-safe, disk-persisted per-chat sticky reply-mode store."""

    def __init__(self, *, storage_path: Optional[Path | str] = DEFAULT_REPLY_MODE_PATH) -> None:
        self._lock = threading.Lock()
        self._path = Path(storage_path).expanduser() if storage_path is not None else None
        self._modes: dict[str, ReplyMode] = {}
        self._load()

    def _load(self) -> None:
        if self._path is None or not self._path.is_file():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if v in ("auto", "always_voice", "always_text"):
                        self._modes[str(k)] = v
        except Exception:
            pass

    def _save_locked(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._modes, indent=2), encoding="utf-8")
            tmp.replace(self._path)
        except Exception:
            pass

    def get_mode(self, chat_id: Optional[str | int] = None) -> ReplyMode:
        key = str(chat_id or "default")
        with self._lock:
            return self._modes.get(key, "auto")

    def set_mode(self, mode: ReplyMode, chat_id: Optional[str | int] = None) -> ReplyMode:
        key = str(chat_id or "default")
        with self._lock:
            self._modes[key] = mode
            self._save_locked()
        return mode

    def should_reply_with_voice(
        self,
        *,
        input_type: str = "text",
        chat_id: Optional[str | int] = None,
    ) -> bool:
        mode = self.get_mode(chat_id)
        if mode == "always_voice":
            return True
        if mode == "always_text":
            return False
        return str(input_type or "text").strip().lower() == "voice"

    def effective_input_type(
        self,
        *,
        input_type: str = "text",
        chat_id: Optional[str | int] = None,
    ) -> str:
        """Return ``'voice'`` or ``'text'`` honoring sticky overrides for downstream reply formatting."""
        return "voice" if self.should_reply_with_voice(input_type=input_type, chat_id=chat_id) else "text"


telegram_reply_mode_store = TelegramReplyModeStore()

__all__ = [
    "ReplyMode",
    "TelegramReplyModeStore",
    "match_reply_mode_command",
    "telegram_reply_mode_store",
]
