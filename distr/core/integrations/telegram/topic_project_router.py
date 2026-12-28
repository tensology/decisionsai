"""Phase 2: Project-Bound Telegram Forum Topics (Multi-Project Executive Cockpit).

Maps Telegram Forum Topic ``(chat_id, topic_id)`` pairs directly to DecisionsAI
projects, Development boards, MemPalace wings, and Cutroom surfaces so each
Topic automatically scopes commands without manual project switching.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path
import threading
from typing import Any, Literal, Optional

TopicSurface = Literal["development", "cutroom", "ops", "general"]

DEFAULT_TOPIC_BINDINGS_PATH = Path.home() / ".decisions" / "cache" / "telegram_topic_bindings.json"


@dataclass(frozen=True)
class TopicBinding:
    chat_id: str
    topic_id: str
    project_slug: str
    project_label: str
    mempalace_wing: str
    surface: TopicSurface = "development"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "TopicBinding":
        surf = str(data.get("surface") or "development").strip().lower()
        if surf not in ("development", "cutroom", "ops", "general"):
            surf = "development"
        slug = str(data.get("project_slug") or "").strip()
        return cls(
            chat_id=str(data.get("chat_id") or ""),
            topic_id=str(data.get("topic_id") or ""),
            project_slug=slug,
            project_label=str(data.get("project_label") or slug),
            mempalace_wing=str(data.get("mempalace_wing") or slug.lower()),
            surface=surf,  # type: ignore[arg-type]
        )


class TopicProjectRouter:
    """Thread-safe, disk-persisted registry binding Telegram Forum Topics to DecisionsAI projects."""

    def __init__(self, *, storage_path: Optional[Path | str] = DEFAULT_TOPIC_BINDINGS_PATH) -> None:
        self._lock = threading.Lock()
        self._path = Path(storage_path).expanduser() if storage_path is not None else None
        self._bindings: dict[str, TopicBinding] = {}
        self._load()

    @staticmethod
    def _key(chat_id: str | int, topic_id: Optional[str | int]) -> str:
        return f"{chat_id}:{topic_id if topic_id is not None else 'root'}"

    def _load(self) -> None:
        if self._path is None or not self._path.is_file():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k, v in raw.items():
                    if isinstance(v, dict):
                        self._bindings[str(k)] = TopicBinding.from_dict(v)
        except Exception:
            pass

    def _save_locked(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            payload = {k: asdict(v) for k, v in self._bindings.items()}
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            tmp.replace(self._path)
        except Exception:
            pass

    def bind_topic(
        self,
        chat_id: str | int,
        topic_id: Optional[str | int],
        *,
        project_slug: str,
        project_label: Optional[str] = None,
        mempalace_wing: Optional[str] = None,
        surface: TopicSurface = "development",
    ) -> TopicBinding:
        slug = project_slug.strip()
        binding = TopicBinding(
            chat_id=str(chat_id),
            topic_id=str(topic_id if topic_id is not None else "root"),
            project_slug=slug,
            project_label=(project_label or slug).strip(),
            mempalace_wing=(mempalace_wing or slug.lower()).strip(),
            surface=surface,
        )
        key = self._key(chat_id, topic_id)
        with self._lock:
            self._bindings[key] = binding
            self._save_locked()
        return binding

    def unbind_topic(self, chat_id: str | int, topic_id: Optional[str | int]) -> bool:
        key = self._key(chat_id, topic_id)
        with self._lock:
            removed = self._bindings.pop(key, None) is not None
            if removed:
                self._save_locked()
            return removed

    def resolve_binding(self, chat_id: str | int, topic_id: Optional[str | int]) -> Optional[TopicBinding]:
        key = self._key(chat_id, topic_id)
        with self._lock:
            return self._bindings.get(key)

    def find_topic_for_project(self, project_slug: str, *, surface: Optional[TopicSurface] = None) -> Optional[TopicBinding]:
        needle = project_slug.strip().lower()
        with self._lock:
            for b in self._bindings.values():
                if b.project_slug.lower() == needle and (surface is None or b.surface == surface):
                    return b
        return None

    def list_bindings(self) -> list[TopicBinding]:
        with self._lock:
            return list(self._bindings.values())


topic_project_router = TopicProjectRouter()

__all__ = [
    "DEFAULT_TOPIC_BINDINGS_PATH",
    "TopicBinding",
    "TopicProjectRouter",
    "TopicSurface",
    "topic_project_router",
]
