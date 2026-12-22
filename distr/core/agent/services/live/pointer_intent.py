"""Deictic Mouse Understanding & Correction Learning for Basejump Live.

Promotes the user's physical cursor from a preemption-only kill-switch into a
real-time spatial intent sensor:
1. `PointerIntentTracker`: tracks cursor dwell, lasso/wiggle gestures, and the
   live AX element + selected text under the user's pointer (`<2 ms` on macOS).
2. `is_deictic_utterance`: detects pointer-referential phrases ("this", "that",
   "here", "there", "what is this", "fix this field").
3. `CorrectionMemory`: learns when Basejump clicks/highlights target A and the
   user immediately clicks target B within 2.5 s, boosting target B on future turns.
"""

from __future__ import annotations

from collections import OrderedDict, deque
from dataclasses import dataclass
import math
import re
import sys
import threading
import time
from typing import Any, Callable, Mapping, Optional

_DEICTIC_RE = re.compile(
    r"\b(?:this|that|here|there|these|those|it|right\s+here|over\s+there|under\s+my\s+(?:mouse|cursor|pointer))\b",
    re.IGNORECASE,
)
_WORD_RE = re.compile(r"[a-z0-9]+")


def is_deictic_utterance(text: str) -> bool:
    """Return True when an utterance references a screen target via pointing words."""
    clean = str(text or "").strip()
    if not clean:
        return False
    return bool(_DEICTIC_RE.search(clean))


def _norm_key(text: str) -> str:
    return " ".join(_WORD_RE.findall(str(text or "").lower()))


@dataclass(frozen=True)
class DeicticPointerSnapshot:
    x: int
    y: int
    dwell_ms: float = 0.0
    lasso_bbox: Optional[tuple[int, int, int, int]] = None
    element_role: str = ""
    element_title: str = ""
    element_bbox: Optional[tuple[int, int, int, int]] = None
    selected_text: str = ""
    owner: str = ""
    window_title: str = ""

    def to_prompt_block(self) -> str:
        """Render a compact 1-line context block for first-turn deictic resolution."""
        parts: list[str] = [f"cursor=({self.x},{self.y})"]
        if self.owner:
            parts.append(f"app={self.owner!r}")
        if self.element_role or self.element_title:
            desc = " ".join(p for p in (self.element_role, repr(self.element_title) if self.element_title else "") if p)
            parts.append(f"under_cursor={desc}")
        if self.element_bbox is not None:
            bx, by, bw, bh = self.element_bbox
            parts.append(f"bbox=({bx},{by},{bw},{bh})")
        if self.dwell_ms >= 300.0:
            parts.append(f"dwell_ms={int(self.dwell_ms)}")
        if self.lasso_bbox is not None:
            lx, ly, lw, lh = self.lasso_bbox
            parts.append(f"lasso=({lx},{ly},{lw},{lh})")
        if self.selected_text:
            snippet = " ".join(self.selected_text.split())[:120]
            parts.append(f"selected={snippet!r}")
        return "[POINTER CONTEXT] " + " | ".join(parts)

    def to_roi_norm_bbox(self, screen_w: int, screen_h: int) -> Optional[tuple[float, float, float, float]]:
        """Convert lasso or element bbox (or cursor neighborhood) into a normalized ROI rect."""
        sw = max(1, int(screen_w))
        sh = max(1, int(screen_h))
        box = self.lasso_bbox or self.element_bbox
        if box is not None:
            bx, by, bw, bh = box
            if bw > 2 and bh > 2:
                return (
                    max(0.0, min(1.0, bx / float(sw))),
                    max(0.0, min(1.0, by / float(sh))),
                    max(0.01, min(1.0, bw / float(sw))),
                    max(0.01, min(1.0, bh / float(sh))),
                )
        # Fallback: 320x240 region centered on cursor
        half_w, half_h = 160.0, 120.0
        x0 = max(0.0, self.x - half_w)
        y0 = max(0.0, self.y - half_h)
        return (
            x0 / float(sw),
            y0 / float(sh),
            min(1.0, (2.0 * half_w) / float(sw)),
            min(1.0, (2.0 * half_h) / float(sh)),
        )


def default_macos_pointer_probe(x: int, y: int) -> dict[str, Any]:
    """Read the macOS AX element and selected text under `(x, y)` in <2 ms."""
    if sys.platform != "darwin":
        return {}
    try:
        import ApplicationServices as AS  # type: ignore

        if not bool(AS.AXIsProcessTrusted()):
            return {}
        sys_el = AS.AXUIElementCreateSystemWide()
        err, elem = AS.AXUIElementCopyElementAtPosition(sys_el, float(x), float(y), None)
        if err != 0 or elem is None:
            return {}

        def _attr(el: Any, name: str) -> Any:
            try:
                e, v = AS.AXUIElementCopyAttributeValue(el, name, None)
                return v if e == 0 else None
            except Exception:
                return None

        role = str(_attr(elem, "AXRole") or "")
        title = str(_attr(elem, "AXTitle") or _attr(elem, "AXDescription") or _attr(elem, "AXHelp") or "")
        if not title:
            val = _attr(elem, "AXValue")
            if isinstance(val, str) and len(val) <= 80:
                title = val.strip()
        selected_text = ""
        sel = _attr(elem, "AXSelectedText")
        if isinstance(sel, str) and sel.strip():
            selected_text = sel.strip()[:200]

        bbox = None
        pos = _attr(elem, "AXPosition")
        size = _attr(elem, "AXSize")
        if pos is not None and size is not None:
            try:
                import Quartz  # type: ignore

                ok_p, pt = Quartz.AXValueGetValue(pos, Quartz.kAXValueCGPointType, None)
                ok_s, sz = Quartz.AXValueGetValue(size, Quartz.kAXValueCGSizeType, None)
                if ok_p and ok_s:
                    bbox = (int(pt.x), int(pt.y), int(sz.width), int(sz.height))
            except Exception:
                bbox = None

        owner = ""
        try:
            perr, pid = AS.AXUIElementGetPid(elem, None)
            if perr == 0 and pid:
                from AppKit import NSRunningApplication  # type: ignore

                app = NSRunningApplication.runningApplicationWithProcessIdentifier_(int(pid))
                if app is not None:
                    owner = str(app.localizedName() or "")
        except Exception:
            owner = ""

        return {
            "element_role": role,
            "element_title": title.strip()[:100],
            "element_bbox": bbox,
            "selected_text": selected_text,
            "owner": owner,
        }
    except Exception:
        return {}


class PointerIntentTracker:
    """Tracks physical cursor dwell, lasso/wiggle gestures, and element-under-pointer context."""

    def __init__(
        self,
        *,
        dwell_radius_px: float = 14.0,
        lasso_window_s: float = 1.2,
        probe_fn: Optional[Callable[[int, int], Mapping[str, Any]]] = None,
    ) -> None:
        self.dwell_radius_px = max(2.0, float(dwell_radius_px))
        self.lasso_window_s = max(0.3, float(lasso_window_s))
        self._probe_fn = probe_fn or default_macos_pointer_probe
        self._lock = threading.RLock()
        self._samples: deque[tuple[float, int, int]] = deque(maxlen=48)
        self._dwell_anchor: Optional[tuple[float, int, int]] = None
        self._last_xy: tuple[int, int] = (0, 0)

    def observe(self, x: int, y: int, *, now: Optional[float] = None) -> None:
        ts = time.monotonic() if now is None else float(now)
        ix, iy = int(x), int(y)
        with self._lock:
            self._last_xy = (ix, iy)
            self._samples.append((ts, ix, iy))
            if self._dwell_anchor is None:
                self._dwell_anchor = (ts, ix, iy)
            else:
                _, ax, ay = self._dwell_anchor
                if math.hypot(ix - ax, iy - ay) > self.dwell_radius_px:
                    self._dwell_anchor = (ts, ix, iy)

    def _detect_lasso_locked(self, now: float) -> Optional[tuple[int, int, int, int]]:
        cutoff = now - self.lasso_window_s
        recent = [(t, x, y) for (t, x, y) in self._samples if t >= cutoff]
        if len(recent) < 6:
            return None
        xs = [p[1] for p in recent]
        ys = [p[2] for p in recent]
        min_x, max_x = min(xs), max(xs)
        min_y, max_y = min(ys), max(ys)
        bw = max_x - min_x
        bh = max_y - min_y
        if bw < 28 or bh < 28 or (bw * bh) < 900:
            return None

        path_len = 0.0
        dx_reversals = 0
        dy_reversals = 0
        prev_sx = 0
        prev_sy = 0
        for i in range(1, len(recent)):
            dx = recent[i][1] - recent[i - 1][1]
            dy = recent[i][2] - recent[i - 1][2]
            path_len += math.hypot(dx, dy)
            sx = 1 if dx > 3 else (-1 if dx < -3 else 0)
            sy = 1 if dy > 3 else (-1 if dy < -3 else 0)
            if sx and prev_sx and sx != prev_sx:
                dx_reversals += 1
            if sy and prev_sy and sy != prev_sy:
                dy_reversals += 1
            if sx:
                prev_sx = sx
            if sy:
                prev_sy = sy

        diag = math.hypot(bw, bh)
        start_end = math.hypot(recent[-1][1] - recent[0][1], recent[-1][2] - recent[0][2])
        is_closed_loop = path_len >= 2.1 * diag and start_end <= 0.65 * diag
        is_wiggle = (dx_reversals + dy_reversals) >= 2 and path_len >= 1.8 * diag
        if is_closed_loop or is_wiggle:
            return (min_x, min_y, bw, bh)
        return None

    def snapshot_deictic_context(
        self,
        *,
        xy: Optional[tuple[int, int]] = None,
        now: Optional[float] = None,
    ) -> DeicticPointerSnapshot:
        ts = time.monotonic() if now is None else float(now)
        if xy is not None:
            self.observe(xy[0], xy[1], now=ts)
        with self._lock:
            cx, cy = self._last_xy
            dwell_ms = 0.0
            if self._dwell_anchor is not None:
                dwell_ms = max(0.0, (ts - self._dwell_anchor[0]) * 1000.0)
            lasso_bbox = self._detect_lasso_locked(ts)

        probe = {}
        try:
            probe = dict(self._probe_fn(cx, cy) or {})
        except Exception:
            probe = {}

        return DeicticPointerSnapshot(
            x=cx,
            y=cy,
            dwell_ms=round(dwell_ms, 1),
            lasso_bbox=lasso_bbox,
            element_role=str(probe.get("element_role") or ""),
            element_title=str(probe.get("element_title") or ""),
            element_bbox=probe.get("element_bbox"),
            selected_text=str(probe.get("selected_text") or ""),
            owner=str(probe.get("owner") or ""),
            window_title=str(probe.get("window_title") or ""),
        )


@dataclass(frozen=True)
class CorrectedTarget:
    label: str
    role: str = ""
    hits: int = 1


class CorrectionMemory:
    """Learns human target corrections when the user clicks target B right after agent clicked A."""

    def __init__(self, *, window_s: float = 2.5, max_entries: int = 128) -> None:
        self.window_s = max(0.3, float(window_s))
        self.max_entries = max(16, int(max_entries))
        self._lock = threading.RLock()
        self._last_agent_action: Optional[tuple[float, str, str, str, int, int]] = None
        self._corrections: OrderedDict[tuple[str, str], CorrectedTarget] = OrderedDict()

    def record_agent_action(
        self,
        *,
        app: str,
        utterance: str,
        target_label: str,
        x: int,
        y: int,
        now: Optional[float] = None,
    ) -> None:
        ts = time.monotonic() if now is None else float(now)
        with self._lock:
            self._last_agent_action = (
                ts,
                _norm_key(app),
                _norm_key(utterance),
                _norm_key(target_label),
                int(x),
                int(y),
            )

    def observe_human_click(
        self,
        *,
        app: str,
        target_label: str,
        role: str = "",
        x: int = 0,
        y: int = 0,
        now: Optional[float] = None,
    ) -> Optional[CorrectedTarget]:
        ts = time.monotonic() if now is None else float(now)
        app_k = _norm_key(app)
        lbl = str(target_label or "").strip()
        lbl_k = _norm_key(lbl)
        if not lbl_k:
            return None
        with self._lock:
            last = self._last_agent_action
            if last is None:
                return None
            last_ts, last_app, last_utt, last_lbl, lx, ly = last
            if (ts - last_ts) > self.window_s:
                self._last_agent_action = None
                return None
            if last_app and app_k and last_app != app_k:
                return None
            if lbl_k == last_lbl and math.hypot(x - lx, y - ly) < 20.0:
                return None
            key = (app_k or last_app, last_utt or last_lbl)
            prev = self._corrections.get(key)
            hits = (prev.hits + 1) if (prev is not None and _norm_key(prev.label) == lbl_k) else 1
            entry = CorrectedTarget(label=lbl, role=str(role or ""), hits=hits)
            self._corrections[key] = entry
            self._corrections.move_to_end(key)
            while len(self._corrections) > self.max_entries:
                self._corrections.popitem(last=False)
            self._last_agent_action = None
            return entry

    def boost_score(
        self,
        *,
        app: str,
        query: str,
        candidate_label: str,
        candidate_role: str = "",
    ) -> float:
        """Return a score boost (0.0 to 0.28) if this candidate matches a learned human correction."""
        key = (_norm_key(app), _norm_key(query))
        cand_k = _norm_key(candidate_label)
        if not cand_k:
            return 0.0
        with self._lock:
            entry = self._corrections.get(key)
        if entry is None:
            return 0.0
        if _norm_key(entry.label) != cand_k:
            return 0.0
        base = min(0.24, 0.16 + 0.04 * (entry.hits - 1))
        if entry.role and candidate_role and entry.role.casefold() == candidate_role.casefold():
            base += 0.04
        return round(min(0.28, base), 4)
