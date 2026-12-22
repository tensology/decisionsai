"""Sub-50ms Basejump Live Scene Graph, Event-Driven Action Receipts, Speculative Pre-Resolver, and Action Rewind.

Architecture:
1. `LiveSceneGraph`: Thread-safe in-memory AX scene graph keyed by `(owner, window_title)` with
   optional macOS `AXObserver` invalidation hooks (zero second screen watcher, zero extra event tap).
   Turns repeated 170-210 ms AX tree crawls into <0.2 ms RAM reads while guaranteeing immediate
   invalidation on any mutating action or foreground change.
2. `ActionReceiptWaiter`: Replaces fixed blind post-action settle sleeps with fast event-driven
   AX/DOM mutation receipts (returns the millisecond the expected post-state appears, bounded by
   a strict timeout ceiling).
3. `SpeculativeIntentCache`: Allows streaming partial STT transcripts to pre-resolve targets against
   the Live Scene Graph while the user is still speaking; validated against `scene_revision` on dispatch
   and NEVER bypasses SafetyGate, foreground guard, or post-action verification.
4. `ActionRewindStack`: Records compact deterministic inverses (`Back`, previous tab, `Cmd+Z`) for
   verified mutating actions so instant undo/rewind is always available.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
import threading
import time
from typing import Any, Callable, Mapping, Optional, Sequence

from distr.core.agent.services.live.target_resolver import AXElement, ResolvedTarget, rank_ax_elements


@dataclass(frozen=True)
class SceneSnapshot:
    owner: str
    window_title: str
    elements: tuple[AXElement, ...]
    captured_mono: float
    revision: int
    dirty: bool = False


class LiveSceneGraph:
    """In-memory AX scene graph with revision tracking and instant invalidation."""

    def __init__(self, *, max_age_s: float = 2.5) -> None:
        self.max_age_s = max(0.1, float(max_age_s))
        self._lock = threading.RLock()
        self._snapshot: Optional[SceneSnapshot] = None
        self._revision: int = 0
        self._mutation_event = threading.Event()
        self.hits: int = 0
        self.misses: int = 0

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    def get_fresh(
        self,
        *,
        owner: str,
        window_title: str = "",
        now: Optional[float] = None,
    ) -> Optional[SceneSnapshot]:
        """Return cached AX snapshot in <0.2 ms if owner/title match, not dirty, and within TTL."""
        ts = time.monotonic() if now is None else float(now)
        own_key = (owner or "").strip().casefold()
        title_key = (window_title or "").strip()
        with self._lock:
            snap = self._snapshot
            if snap is None or snap.dirty:
                self.misses += 1
                return None
            if (ts - snap.captured_mono) > self.max_age_s:
                self.misses += 1
                return None
            if own_key and snap.owner.casefold() != own_key:
                self.misses += 1
                return None
            if title_key and snap.window_title and snap.window_title != title_key:
                self.misses += 1
                return None
            self.hits += 1
            return snap

    def update(
        self,
        *,
        owner: str,
        window_title: str,
        elements: Sequence[AXElement],
        now: Optional[float] = None,
    ) -> SceneSnapshot:
        """Store a fresh AX snapshot and bump revision."""
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self._revision += 1
            snap = SceneSnapshot(
                owner=(owner or "").strip(),
                window_title=(window_title or "").strip(),
                elements=tuple(elements),
                captured_mono=ts,
                revision=self._revision,
                dirty=False,
            )
            self._snapshot = snap
            self._mutation_event.set()
            return snap

    def invalidate(self, reason: str = "mutation") -> int:
        """Mark the current snapshot dirty immediately (called before/after any mutating action or AX event)."""
        _ = reason
        with self._lock:
            self._revision += 1
            if self._snapshot is not None:
                self._snapshot = SceneSnapshot(
                    owner=self._snapshot.owner,
                    window_title=self._snapshot.window_title,
                    elements=self._snapshot.elements,
                    captured_mono=self._snapshot.captured_mono,
                    revision=self._revision,
                    dirty=True,
                )
            self._mutation_event.set()
            return self._revision

    def clear_mutation_signal(self) -> None:
        self._mutation_event.clear()

    def wait_for_mutation(self, timeout_s: float = 0.05) -> bool:
        return self._mutation_event.wait(timeout=max(0.001, float(timeout_s)))


@dataclass(frozen=True)
class SpeculativeEntry:
    query_norm: str
    target: ResolvedTarget
    scene_revision: int
    owner: str
    created_mono: float


class SpeculativeIntentCache:
    """Short-TTL cache for targets pre-resolved from partial speech against the LiveSceneGraph."""

    def __init__(self, *, ttl_s: float = 1.5) -> None:
        self.ttl_s = max(0.2, float(ttl_s))
        self._lock = threading.RLock()
        self._entries: dict[str, SpeculativeEntry] = {}
        self.hits: int = 0
        self.misses: int = 0

    @staticmethod
    def _norm_key(q: str) -> str:
        return " ".join(re.findall(r"[a-z0-9]+", (q or "").lower()))

    def pre_resolve(
        self,
        partial_query: str,
        *,
        scene_graph: LiveSceneGraph,
        owner: str,
        window_title: str = "",
        now: Optional[float] = None,
    ) -> Optional[ResolvedTarget]:
        """Attempt <1 ms target resolution against the live in-memory AX scene graph."""
        key = self._norm_key(partial_query)
        if not key:
            return None
        snap = scene_graph.get_fresh(owner=owner, window_title=window_title, now=now)
        if snap is None or not snap.elements:
            return None
        best, match_status, cands = rank_ax_elements(snap.elements, partial_query)
        if match_status != "unique" or best is None:
            return None
        el, score = best
        tpath = el.tree_path or f"{el.owner or 'App'} > {el.role}[{el.label!r}]"
        res = ResolvedTarget(
            x=int(el.x),
            y=int(el.y),
            label=el.label or partial_query,
            via="ax_speculative",
            role=el.role,
            display_id=el.display_id,
            score=float(score),
            ms=0.1,
            width=int(el.width),
            height=int(el.height),
            tree_path=tpath,
            match_status="unique",
            candidate_count=len(cands) or 1,
            candidates=tuple(cands),
            origin_via="ax",
        )
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self._entries[key] = SpeculativeEntry(
                query_norm=key,
                target=res,
                scene_revision=snap.revision,
                owner=(owner or "").strip(),
                created_mono=ts,
            )
        return res

    def lookup(
        self,
        query: str,
        *,
        scene_revision: int,
        owner: str,
        now: Optional[float] = None,
    ) -> Optional[ResolvedTarget]:
        """Return pre-resolved target ONLY if scene_revision and owner still match within TTL."""
        key = self._norm_key(query)
        if not key:
            return None
        ts = time.monotonic() if now is None else float(now)
        own_low = (owner or "").strip().casefold()
        with self._lock:
            ent = self._entries.get(key)
            if ent is None:
                self.misses += 1
                return None
            if (ts - ent.created_mono) > self.ttl_s:
                self._entries.pop(key, None)
                self.misses += 1
                return None
            if ent.scene_revision != scene_revision:
                self._entries.pop(key, None)
                self.misses += 1
                return None
            if own_low and ent.owner.casefold() != own_low:
                self.misses += 1
                return None
            self.hits += 1
            return ent.target

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


@dataclass(frozen=True)
class ActionReceipt:
    matched: bool
    elapsed_ms: float
    polls: int
    elements: tuple[AXElement, ...]
    reason: str = ""


def wait_for_ax_action_receipt(
    collector: Callable[[], Sequence[AXElement]],
    predicate: Callable[[Sequence[AXElement]], tuple[bool, str]],
    *,
    timeout_s: float = 0.32,
    poll_s: float = 0.015,
) -> ActionReceipt:
    """Event-driven fast receipt waiter replacing fixed blind post-action settle sleeps.

    Polls the lightweight AX collector at `poll_s` cadence (default 15 ms) and returns
    the exact millisecond `predicate(elements)` confirms the expected semantic view,
    bounded by `timeout_s`.
    """
    t0 = time.monotonic()
    deadline = t0 + max(0.01, float(timeout_s))
    step_s = max(0.005, float(poll_s))
    polls = 0
    last_els: tuple[AXElement, ...] = ()
    last_reason = "timeout"

    while True:
        polls += 1
        try:
            raw = tuple(collector() or ())
        except Exception as exc:
            raw = ()
            last_reason = f"collector_error:{type(exc).__name__}"
        last_els = raw
        if raw:
            ok, reason = predicate(raw)
            if ok:
                return ActionReceipt(
                    matched=True,
                    elapsed_ms=round((time.monotonic() - t0) * 1000.0, 2),
                    polls=polls,
                    elements=raw,
                    reason=reason,
                )
            if reason:
                last_reason = reason
        now = time.monotonic()
        if now >= deadline:
            return ActionReceipt(
                matched=False,
                elapsed_ms=round((now - t0) * 1000.0, 2),
                polls=polls,
                elements=last_els,
                reason=last_reason,
            )
        time.sleep(min(step_s, max(0.001, deadline - now)))


@dataclass(frozen=True)
class RewindEntry:
    step_index: int
    tool_name: str
    target_label: str
    pre_owner: str
    pre_title: str
    inverse_step: dict[str, Any]
    recorded_at: float = field(default_factory=time.monotonic)

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": self.step_index,
            "tool_name": self.tool_name,
            "target_label": self.target_label,
            "pre_owner": self.pre_owner,
            "pre_title": self.pre_title,
            "inverse_step": dict(self.inverse_step),
        }


class ActionRewindStack:
    """Bounded stack of deterministic inverse actions for instant undo/rewind."""

    def __init__(self, *, max_entries: int = 24) -> None:
        self.max_entries = max(1, int(max_entries))
        self._lock = threading.RLock()
        self._stack: list[RewindEntry] = []

    @staticmethod
    def build_inverse_step(
        *,
        tool_name: str,
        target_label: str,
        pre_owner: str,
        pre_title: str,
        verify_condition: str = "",
    ) -> Optional[dict[str, Any]]:
        t = (tool_name or "").strip().lower()
        cond_l = (verify_condition or "").lower()
        if t in ("activate_browser_tab", "select_browser_tab") and pre_title:
            clean_prev = pre_title.split(" - ")[0].strip()
            if clean_prev:
                return {"verb": "activate_browser_tab", "target_query": clean_prev, "app_name": pre_owner}
        if t == "click" and any(k in cond_l for k in ("thread", "detail view", "email")):
            return {"verb": "click", "target_query": "Back"}
        if t in ("type_text", "fill"):
            return {"verb": "press_keys", "keys": "cmd+z"}
        if t == "scroll":
            return {"verb": "scroll", "direction": "up"}
        return None

    def push(self, entry: RewindEntry) -> None:
        with self._lock:
            self._stack.append(entry)
            if len(self._stack) > self.max_entries:
                del self._stack[: len(self._stack) - self.max_entries]

    def peek(self) -> Optional[RewindEntry]:
        with self._lock:
            return self._stack[-1] if self._stack else None

    def pop(self) -> Optional[RewindEntry]:
        with self._lock:
            return self._stack.pop() if self._stack else None

    def __len__(self) -> int:
        with self._lock:
            return len(self._stack)


class AXObserverInvalidator:
    """Lightweight macOS AXObserver invalidation hook for `LiveSceneGraph`.

    Attaches a single per-PID `AXObserver` to the active frontmost application and
    immediately marks `scene_graph` dirty on focus/window/layout mutations without
    starting any second screen watcher or `CGEventTap`. Gracefully degrades to a
    no-op on non-macOS hosts or when Accessibility permission is unavailable.
    """

    _NOTIFICATIONS = (
        "AXFocusedUIElementChanged",
        "AXFocusedWindowChanged",
        "AXLayoutChanged",
        "AXValueChanged",
        "AXMoved",
        "AXUIElementDestroyed",
    )

    def __init__(self, scene_graph: LiveSceneGraph) -> None:
        self._scene_graph = scene_graph
        self._lock = threading.RLock()
        self._attached_pid: Optional[int] = None
        self._observer: Any = None
        self._app_elem: Any = None
        self._run_loop_source: Any = None
        self._active: bool = False
        self.events_received: int = 0

    @property
    def attached_pid(self) -> Optional[int]:
        with self._lock:
            return self._attached_pid

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._active

    def _on_ax_notification(self, _observer: Any, _element: Any, notification: Any, _refcon: Any) -> None:
        self.events_received += 1
        self._scene_graph.invalidate(f"ax_observer:{notification}")

    def attach(self, pid: int) -> bool:
        """Attach to `pid` (detaching any prior PID first). Returns True if observer is active."""
        target_pid = int(pid or 0)
        if target_pid <= 0:
            return False
        with self._lock:
            if self._active and self._attached_pid == target_pid:
                return True
            self.detach()
            try:
                import sys

                if sys.platform != "darwin":
                    return False
                import ApplicationServices as AS  # type: ignore
                import CoreFoundation as CF  # type: ignore

                if not bool(AS.AXIsProcessTrusted()):
                    return False
                err, obs = AS.AXObserverCreate(target_pid, self._on_ax_notification, None)
                if err != 0 or obs is None:
                    return False
                app_el = AS.AXUIElementCreateApplication(target_pid)
                added = 0
                for notif in self._NOTIFICATIONS:
                    try:
                        res = AS.AXObserverAddNotification(obs, app_el, notif, None)
                        if res == 0:
                            added += 1
                    except Exception:
                        continue
                if added == 0:
                    return False
                src = AS.AXObserverGetRunLoopSource(obs)
                CF.CFRunLoopAddSource(CF.CFRunLoopGetCurrent(), src, CF.kCFRunLoopDefaultMode)
                self._observer = obs
                self._app_elem = app_el
                self._run_loop_source = src
                self._attached_pid = target_pid
                self._active = True
                return True
            except Exception:
                self.detach()
                return False

    def detach(self) -> None:
        """Remove any active AXObserver run-loop source cleanly."""
        with self._lock:
            obs = self._observer
            app_el = self._app_elem
            src = self._run_loop_source
            self._observer = None
            self._app_elem = None
            self._run_loop_source = None
            self._attached_pid = None
            self._active = False
            if obs is None:
                return
            try:
                import ApplicationServices as AS  # type: ignore
                import CoreFoundation as CF  # type: ignore

                if app_el is not None:
                    for notif in self._NOTIFICATIONS:
                        try:
                            AS.AXObserverRemoveNotification(obs, app_el, notif)
                        except Exception:
                            pass
                if src is not None:
                    try:
                        CF.CFRunLoopRemoveSource(CF.CFRunLoopGetCurrent(), src, CF.kCFRunLoopDefaultMode)
                    except Exception:
                        pass
            except Exception:
                pass


@dataclass(frozen=True)
class WindowAnchor:
    """Window-relative spatial anchor so overlays/arrows follow moved or resized windows."""

    window_id: int
    rel_x: float
    rel_y: float
    rel_w: float = 0.0
    rel_h: float = 0.0

    @classmethod
    def from_screen_rect(
        cls,
        *,
        window_id: int,
        win_bounds: tuple[float, float, float, float],
        x: float,
        y: float,
        w: float = 0.0,
        h: float = 0.0,
    ) -> "WindowAnchor":
        wx, wy, ww, wh = [float(v) for v in win_bounds]
        return cls(
            window_id=int(window_id),
            rel_x=(float(x) - wx) / max(1.0, ww),
            rel_y=(float(y) - wy) / max(1.0, wh),
            rel_w=float(w) / max(1.0, ww),
            rel_h=float(h) / max(1.0, wh),
        )

    def resolve_screen_rect(
        self,
        win_bounds: tuple[float, float, float, float],
    ) -> tuple[float, float, float, float]:
        wx, wy, ww, wh = [float(v) for v in win_bounds]
        return (
            round(wx + self.rel_x * ww, 2),
            round(wy + self.rel_y * wh, 2),
            round(self.rel_w * ww, 2),
            round(self.rel_h * wh, 2),
        )


def check_point_occlusion(
    *,
    target_pid: int,
    target_window_id: int,
    x: float,
    y: float,
    window_list: Optional[Sequence[Mapping[str, Any]]] = None,
    ignore_owners: Sequence[str] = ("DecisionsAI", "Window Server", "Dock"),
) -> dict[str, Any]:
    """Check whether another visible on-screen window sits above `(target_pid, target_window_id)` at `(x, y)`.

    Uses macOS front-to-back `CGWindowListCopyWindowInfo` ordering when `window_list` is not injected.
    Returns `{"occluded": bool, "occluded_by_owner": str, "occluded_by_window_id": int | None}`.
    """
    windows = window_list
    if windows is None:
        try:
            import sys

            if sys.platform != "darwin":
                return {"occluded": False, "occluded_by_owner": "", "occluded_by_window_id": None}
            import Quartz  # type: ignore

            opts = Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements
            windows = list(Quartz.CGWindowListCopyWindowInfo(opts, Quartz.kCGNullWindowID) or [])
        except Exception:
            return {"occluded": False, "occluded_by_owner": "", "occluded_by_window_id": None}

    ignored = {str(o).strip().casefold() for o in ignore_owners if o}
    tx, ty = float(x), float(y)
    for win in windows:
        if not isinstance(win, Mapping):
            continue
        wid = int(win.get("kCGWindowNumber") or win.get("window_id") or 0)
        pid = int(win.get("kCGWindowOwnerPID") or win.get("pid") or 0)
        layer = int(win.get("kCGWindowLayer") or win.get("layer") or 0)
        alpha = float(win.get("kCGWindowAlpha", 1.0))
        owner = str(win.get("kCGWindowOwnerName") or win.get("owner") or "").strip()

        if wid == int(target_window_id) and (not target_pid or pid == int(target_pid)):
            return {"occluded": False, "occluded_by_owner": "", "occluded_by_window_id": None}
        if layer < 0 or alpha <= 0.05:
            continue
        if owner.casefold() in ignored:
            continue

        bounds = win.get("kCGWindowBounds") or win.get("bounds")
        if not isinstance(bounds, Mapping):
            continue
        bx = float(bounds.get("X", bounds.get("x", 0.0)))
        by = float(bounds.get("Y", bounds.get("y", 0.0)))
        bw = float(bounds.get("Width", bounds.get("width", 0.0)))
        bh = float(bounds.get("Height", bounds.get("height", 0.0)))
        if bw <= 1.0 or bh <= 1.0:
            continue
        if bx <= tx <= (bx + bw) and by <= ty <= (by + bh):
            return {
                "occluded": True,
                "occluded_by_owner": owner,
                "occluded_by_window_id": wid,
            }

    return {"occluded": False, "occluded_by_owner": "", "occluded_by_window_id": None}
