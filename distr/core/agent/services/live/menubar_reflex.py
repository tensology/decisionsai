"""Zero-cost (<15 ms) macOS AXMenuBar Reflex Router for Basejump Live.

Resolves spoken app commands ("archive", "new tab", "find", "save", "export",
"close window", "zoom in") directly against the active/bound application's
cached `AXMenuBar` tree and triggers `AXPress` on the matching `AXMenuItem`.
Works across every native macOS app without memorizing keyboard shortcuts or
waking a cloud LLM.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
import sys
import threading
import time
from typing import Any, Callable, Optional, Sequence

_PREFIX_RE = re.compile(
    r"^(?:(?:please|ok|okay|hey|just|can\s+you|go\s+ahead\s+and)\s+)*",
    re.IGNORECASE,
)
_WORD_RE = re.compile(r"[a-z0-9]+")

# Destructive menu commands that must NEVER fire silently as a $0 reflex
_BLOCKED_DESTRUCTIVE_WORDS = frozenset({
    "delete", "erase", "empty", "trash", "quit", "shutdown", "restart",
    "reset", "format", "wipe", "remove", "send", "pay", "purchase", "buy",
    "submit", "sign out", "log out",
})


@dataclass(frozen=True)
class MenuBarItem:
    title: str
    path: tuple[str, ...]
    enabled: bool = True
    cmd_char: str = ""
    ax_element: Any = None


@dataclass(frozen=True)
class MenuBarMatch:
    item: MenuBarItem
    score: float
    caption: str


def _norm(text: str) -> str:
    return " ".join(_WORD_RE.findall(str(text or "").lower()))


def default_macos_menubar_collector(pid: int) -> list[MenuBarItem]:
    """Enumerate top-level menu bar items (depth <= 2) for `pid` via macOS Accessibility."""
    if sys.platform != "darwin" or int(pid or 0) <= 0:
        return []
    try:
        import ApplicationServices as AS  # type: ignore

        if not bool(AS.AXIsProcessTrusted()):
            return []

        def _attr(el: Any, name: str) -> Any:
            try:
                err, val = AS.AXUIElementCopyAttributeValue(el, name, None)
                return val if err == 0 else None
            except Exception:
                return None

        app = AS.AXUIElementCreateApplication(int(pid))
        menu_bar = _attr(app, "AXMenuBar")
        if menu_bar is None:
            return []
        top_items = _attr(menu_bar, "AXChildren") or []
        collected: list[MenuBarItem] = []

        for top in top_items:
            top_title = str(_attr(top, "AXTitle") or "").strip()
            if not top_title or top_title == "Apple":
                continue
            sub_menus = _attr(top, "AXChildren") or []
            for sub in sub_menus:
                entries = _attr(sub, "AXChildren") or []
                for entry in entries:
                    title = str(_attr(entry, "AXTitle") or "").strip()
                    if not title:
                        continue
                    enabled = _attr(entry, "AXEnabled")
                    if enabled is False:
                        continue
                    cmd_char = str(_attr(entry, "AXMenuItemCmdChar") or "").strip()
                    collected.append(
                        MenuBarItem(
                            title=title,
                            path=(top_title, title),
                            enabled=True,
                            cmd_char=cmd_char,
                            ax_element=entry,
                        )
                    )
        return collected
    except Exception:
        return []


def default_macos_menubar_press(item: MenuBarItem) -> bool:
    """Invoke `AXPress` directly on a macOS `AXMenuItem`."""
    if sys.platform != "darwin" or item.ax_element is None:
        return False
    try:
        import ApplicationServices as AS  # type: ignore

        err = AS.AXUIElementPerformAction(item.ax_element, "AXPress")
        return err == 0
    except Exception:
        return False


class MenuBarReflexRouter:
    """Per-PID cached AXMenuBar matcher and $0 reflex executor."""

    def __init__(
        self,
        *,
        ttl_s: float = 10.0,
        collector_fn: Optional[Callable[[int], Sequence[MenuBarItem]]] = None,
        press_fn: Optional[Callable[[MenuBarItem], bool]] = None,
    ) -> None:
        self.ttl_s = max(1.0, float(ttl_s))
        self._collector_fn = collector_fn or default_macos_menubar_collector
        self._press_fn = press_fn or default_macos_menubar_press
        self._lock = threading.RLock()
        self._cache: dict[int, tuple[float, tuple[MenuBarItem, ...]]] = {}

    def invalidate(self, pid: Optional[int] = None) -> None:
        with self._lock:
            if pid is None:
                self._cache.clear()
            else:
                self._cache.pop(int(pid), None)

    def get_items(self, pid: int, *, now: Optional[float] = None) -> tuple[MenuBarItem, ...]:
        ts = time.monotonic() if now is None else float(now)
        p = int(pid or 0)
        if p <= 0:
            return ()
        with self._lock:
            cached = self._cache.get(p)
            if cached is not None and (ts - cached[0]) <= self.ttl_s:
                return cached[1]
        items = tuple(self._collector_fn(p) or ())
        with self._lock:
            self._cache[p] = (ts, items)
        return items

    def match(
        self,
        utterance: str,
        *,
        pid: int,
        now: Optional[float] = None,
        min_score: float = 0.90,
    ) -> Optional[MenuBarMatch]:
        cleaned = _PREFIX_RE.sub("", str(utterance or "").strip()).strip(" .!?")
        q_norm = _norm(cleaned)
        if not q_norm or len(q_norm.split()) > 5:
            return None
        if any(w in q_norm for w in _BLOCKED_DESTRUCTIVE_WORDS):
            return None

        items = self.get_items(pid, now=now)
        if not items:
            return None

        best: Optional[MenuBarMatch] = None
        for item in items:
            if not item.enabled:
                continue
            t_norm = _norm(item.title)
            if not t_norm:
                continue
            if any(w in t_norm for w in _BLOCKED_DESTRUCTIVE_WORDS):
                continue

            score = 0.0
            if q_norm == t_norm:
                score = 1.0
            elif t_norm.startswith(q_norm + " ") and len(q_norm) >= 4:
                score = 0.92
            elif q_norm == _norm(" ".join(item.path)):
                score = 0.98
            if score >= min_score and (best is None or score > best.score):
                best = MenuBarMatch(
                    item=item,
                    score=score,
                    caption=f"Menu: {' > '.join(item.path)}",
                )
        return best

    def execute(self, match: MenuBarMatch) -> bool:
        return bool(self._press_fn(match.item))
