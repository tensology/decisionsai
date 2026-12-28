"""Shared Working Blackboard for multi-agent session coordination.

Game-AI-inspired live scratchpad shared across all agents in a session
(Hayley, Oracle, Atlas, Lhama, Nova) so specialists collaborate automatically
without requiring manual group chats or @mentions.

Tracks:
  - ``active_goal``: current user objective
  - ``open_unknowns``: unresolved questions posted by the voice host
  - ``verified_facts``: answers discovered by specialists or tools
  - ``browser_context``: active tab titles / URLs when available
  - ``active_dev_jobs``: dispatched Development workstreams/tickets
  - ``whispers``: IFB earpiece queue for the voice host to speak naturally
"""

from __future__ import annotations

from dataclasses import dataclass, field
import threading
import time
import uuid
from typing import Any, Callable


@dataclass
class BlackboardEntry:
    """One timestamped entry on the shared blackboard."""

    id: str
    kind: str  # "unknown" | "fact" | "dev_job" | "browser" | "whisper"
    author: str
    content: str
    target_agent: str | None = None
    resolved: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)


Subscriber = Callable[[BlackboardEntry, "SharedBlackboard"], None]


class SharedBlackboard:
    """Thread-safe shared working memory for one conversation/session."""

    def __init__(self, session_id: str) -> None:
        self.session_id = str(session_id)
        self._lock = threading.RLock()
        self.active_goal: str = ""
        self._entries: list[BlackboardEntry] = []
        self._whispers: list[BlackboardEntry] = []
        self._subscribers: dict[str, list[Subscriber]] = {}
        self.dev_hysteresis_turns: int = 0

    def set_goal(self, goal: str) -> None:
        with self._lock:
            self.active_goal = (goal or "").strip()[:400]

    def subscribe(self, kind: str, handler: Subscriber) -> None:
        """Subscribe a specialist handler to blackboard events of ``kind`` (or ``'*'``)."""
        with self._lock:
            self._subscribers.setdefault(kind, []).append(handler)

    def _notify(self, entry: BlackboardEntry) -> None:
        with self._lock:
            handlers = list(self._subscribers.get(entry.kind, ())) + list(
                self._subscribers.get("*", ())
            )
        for handler in handlers:
            try:
                handler(entry, self)
            except Exception:
                # Never let a subscriber crash the blackboard or voice loop.
                pass

    def post_unknown(
        self,
        question: str,
        *,
        author: str = "Hayley",
        target_agent: str | None = "Oracle",
        metadata: dict[str, Any] | None = None,
    ) -> BlackboardEntry:
        entry = BlackboardEntry(
            id=f"unk_{uuid.uuid4().hex[:8]}",
            kind="unknown",
            author=author,
            content=(question or "").strip(),
            target_agent=target_agent,
            metadata=dict(metadata or {}),
        )
        with self._lock:
            self._entries.append(entry)
        self._notify(entry)
        return entry

    def post_fact(
        self,
        fact: str,
        *,
        author: str = "Oracle",
        resolves_unknown_id: str | None = None,
        whisper_to_host: bool = True,
        metadata: dict[str, Any] | None = None,
    ) -> BlackboardEntry:
        entry = BlackboardEntry(
            id=f"fact_{uuid.uuid4().hex[:8]}",
            kind="fact",
            author=author,
            content=(fact or "").strip(),
            metadata=dict(metadata or {}),
        )
        with self._lock:
            self._entries.append(entry)
            if resolves_unknown_id:
                for existing in self._entries:
                    if existing.id == resolves_unknown_id:
                        existing.resolved = True
            if whisper_to_host:
                whisper = BlackboardEntry(
                    id=f"wh_{uuid.uuid4().hex[:8]}",
                    kind="whisper",
                    author=author,
                    content=entry.content,
                    target_agent="Hayley",
                    metadata={"fact_id": entry.id, **entry.metadata},
                )
                self._whispers.append(whisper)
        self._notify(entry)
        return entry

    def post_dev_job(
        self,
        summary: str,
        *,
        author: str = "Hayley",
        target_agent: str = "Atlas",
        ticket_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> BlackboardEntry:
        meta = dict(metadata or {})
        if ticket_id:
            meta["ticket_id"] = ticket_id
        entry = BlackboardEntry(
            id=f"dev_{uuid.uuid4().hex[:8]}",
            kind="dev_job",
            author=author,
            content=(summary or "").strip(),
            target_agent=target_agent,
            metadata=meta,
        )
        with self._lock:
            self._entries.append(entry)
            self.dev_hysteresis_turns = 3
        self._notify(entry)
        return entry

    def update_browser_context(self, tabs: list[str], *, author: str = "System") -> None:
        cleaned = [str(t).strip() for t in (tabs or []) if str(t).strip()][:8]
        with self._lock:
            self._entries = [e for e in self._entries if e.kind != "browser"]
            if cleaned:
                self._entries.append(
                    BlackboardEntry(
                        id=f"br_{uuid.uuid4().hex[:8]}",
                        kind="browser",
                        author=author,
                        content=" | ".join(cleaned),
                    )
                )

    def drain_whispers(self) -> list[BlackboardEntry]:
        """Pop all pending IFB whispers for the voice host."""
        with self._lock:
            out = list(self._whispers)
            self._whispers.clear()
            return out

    def open_unknowns(self) -> list[BlackboardEntry]:
        with self._lock:
            return [e for e in self._entries if e.kind == "unknown" and not e.resolved]

    def verified_facts(self) -> list[BlackboardEntry]:
        with self._lock:
            return [e for e in self._entries if e.kind == "fact"]

    def active_dev_jobs(self) -> list[BlackboardEntry]:
        with self._lock:
            return [e for e in self._entries if e.kind == "dev_job" and not e.resolved]

    def render_for_prompt(self, *, max_chars: int = 1200) -> str:
        """Render a compact, high-signal snapshot for any agent's context window."""
        with self._lock:
            lines: list[str] = []
            if self.active_goal:
                lines.append(f"Goal: {self.active_goal}")
            browser = [e for e in self._entries if e.kind == "browser"]
            if browser:
                lines.append(f"Open browser tabs: {browser[-1].content}")
            facts = self.verified_facts()[-4:]
            if facts:
                lines.append("Verified facts:")
                for f in facts:
                    lines.append(f"- ({f.author}) {f.content}")
            unknowns = self.open_unknowns()[-3:]
            if unknowns:
                lines.append("Open unknowns:")
                for u in unknowns:
                    lines.append(f"- ({u.target_agent or 'Specialist'}) {u.content}")
            dev_jobs = self.active_dev_jobs()[-3:]
            if dev_jobs:
                lines.append("Active Development jobs:")
                for j in dev_jobs:
                    lines.append(f"- ({j.target_agent or 'Atlas'}) {j.content}")
            text = "\n".join(lines).strip()
            return text[:max_chars]


_BOARD_LOCK = threading.RLock()
_BOARDS: dict[str, SharedBlackboard] = {}


def get_shared_blackboard(session_id: str | int) -> SharedBlackboard:
    key = str(session_id or "default")
    with _BOARD_LOCK:
        board = _BOARDS.get(key)
        if board is None:
            board = SharedBlackboard(key)
            _BOARDS[key] = board
        return board


def clear_shared_blackboard(session_id: str | int) -> None:
    key = str(session_id or "default")
    with _BOARD_LOCK:
        _BOARDS.pop(key, None)
