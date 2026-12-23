"""Local Screen Object Index + hit-test Lock-On for Basejump Live (Phase 1).

The Lock-On targeting architecture flips who does the perceptual work: the local
machine owns perception and pixels, and the model only chooses *which* object to
act on. This module is the first pillar:

1. ``ScreenIndex`` / ``build_screen_index`` — an on-device, token-free object
   graph that fuses macOS Accessibility (AX) elements (exact desktop rects +
   identity) with Apple Vision OCR text boxes (computed locally on the Apple
   Neural Engine, ~15-30 ms).  OCR boxes that fall inside an AX element are
   merged into it (adopting the OCR text when the AX label is empty) instead of
   duplicating it.

2. ``hit_test_point`` — reads the real AX element under a desktop point via
   ``AXUIElementCopyElementAtPosition`` (<2 ms, $0), including its ancestor
   chain so a hit on a static-text child still identifies the button/row/tab
   that owns it.

3. ``lock_on_object`` / ``lock_resolved_target`` — verifies a resolved target
   point *before* any click is dispatched.  If the element under the point does
   not match the target, it micro-probes a small lattice inside the target's
   own bounds and returns the first matching point, or reports ``mismatch`` /
   ``unverified`` honestly.  Nothing in this module calls a cloud model.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import logging
import re
import sys
import threading
import time
from typing import Any, Callable, Iterable, Mapping, Optional, Sequence

from .ane_grounder import score_ocr_label_match

logger = logging.getLogger(__name__)

_WORD_RE = re.compile(r"[a-z0-9]+")

# Role hints used by ScreenIndex.find() when the query names a control kind.
_ROLE_HINT_WORDS = (
    "button",
    "tab",
    "link",
    "field",
    "text field",
    "search",
    "row",
    "menu",
    "icon",
    "checkbox",
    "toggle",
    "slider",
)

# Roles that are worth indexing even without a label (icon-only controls).
_INTERACTIVE_ROLE_HINTS = (
    "button",
    "link",
    "tab",
    "row",
    "menuitem",
    "menu item",
    "textfield",
    "text field",
    "checkbox",
    "radio",
    "popup",
    "combo",
    "slider",
    "switch",
    "toggle",
    "cell",
    "search",
    "image",
)

_CONTROL_ROLE_HINTS = (
    "button",
    "link",
    "tab",
    "row",
    "menuitem",
    "checkbox",
    "radio",
    "cell",
    "popup",
    "combo",
    "slider",
    "switch",
    "toggle",
)

_TEXT_LIKE_ROLE_HINTS = ("statictext", "text", "image")


def _norm_label(text: str) -> str:
    return " ".join(_WORD_RE.findall(str(text or "").lower()))


def _is_interactive_role(role: str) -> bool:
    r = (role or "").lower()
    return any(h in r for h in _INTERACTIVE_ROLE_HINTS)


def _role_hint_in_query(query: str) -> Optional[str]:
    q = (query or "").lower()
    for hint in _ROLE_HINT_WORDS:
        if re.search(r"\b" + re.escape(hint) + r"\b", q):
            return hint
    return None


def _role_matches_hint(role: str, hint: str) -> bool:
    r = (role or "").lower()
    h = (hint or "").lower().replace(" ", "")
    if not r or not h:
        return False
    return h in r.replace(" ", "")


# ---------------------------------------------------------------------------
# Objects
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScreenObject:
    """One clickable/visible object in the local screen index.

    ``x`` / ``y`` is the object's centre in desktop points (same convention as
    ``AXElement`` and ``ResolvedTarget``); ``width`` / ``height`` are its extent.
    """

    id: str
    index: int
    role: str
    label: str
    x: int
    y: int
    width: int
    height: int
    display_id: str = ""
    owner: str = ""
    source: str = "ax"  # "ax" | "ocr" | "vision"
    confidence: float = 1.0
    tree_path: str = ""

    @property
    def left(self) -> int:
        return int(round(self.x - self.width / 2.0))

    @property
    def top(self) -> int:
        return int(round(self.y - self.height / 2.0))

    @property
    def area(self) -> int:
        return max(0, int(self.width)) * max(0, int(self.height))

    @property
    def identity(self) -> str:
        return "|".join(
            [
                str(self.source or ""),
                str(self.owner or ""),
                str(self.role or ""),
                _norm_label(self.label),
            ]
        )

    def bounds(self) -> dict[str, int]:
        return {
            "x": self.left,
            "y": self.top,
            "width": int(self.width),
            "height": int(self.height),
        }

    def contains(self, px: float, py: float, *, pad: int = 0) -> bool:
        return (
            self.left - pad <= float(px) <= self.left + int(self.width) + pad
            and self.top - pad <= float(py) <= self.top + int(self.height) + pad
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "index": self.index,
            "role": self.role,
            "label": self.label,
            "x": int(self.x),
            "y": int(self.y),
            "width": int(self.width),
            "height": int(self.height),
            "bounds": self.bounds(),
            "display_id": self.display_id,
            "owner": self.owner,
            "source": self.source,
            "confidence": round(float(self.confidence), 3),
        }


def _stable_object_id(source: str, role: str, label: str, display_id: str, x: int, y: int) -> str:
    """Deterministic id from identity + coarse position (stable across rebuilds of the same screen)."""
    key = "|".join(
        [
            source or "",
            role or "",
            _norm_label(label),
            str(display_id or ""),
            str(int(round(x / 8.0))),
            str(int(round(y / 8.0))),
        ]
    )
    digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:10]
    return f"{source or 'obj'}:{digest}"


# ---------------------------------------------------------------------------
# Index
# ---------------------------------------------------------------------------


class ScreenIndex:
    """A numbered, queryable snapshot of the objects on screen."""

    def __init__(
        self,
        objects: Sequence[ScreenObject],
        *,
        bounds: Optional[Mapping[str, int]] = None,
        display_id: str = "",
        revision: int = 1,
        captured_at: Optional[float] = None,
        build_ms: float = 0.0,
    ) -> None:
        self.objects: tuple[ScreenObject, ...] = tuple(objects)
        self.bounds: Optional[dict[str, int]] = dict(bounds) if bounds else None
        self.display_id = str(display_id or "")
        self.revision = int(revision)
        self.captured_at = float(captured_at if captured_at is not None else time.time())
        self.build_ms = float(build_ms)
        self._by_id = {o.id: o for o in self.objects}

    def __len__(self) -> int:
        return len(self.objects)

    def __iter__(self):
        return iter(self.objects)

    def get(self, object_id: str) -> Optional[ScreenObject]:
        return self._by_id.get(str(object_id or ""))

    def get_by_index(self, index: int) -> Optional[ScreenObject]:
        try:
            i = int(index)
        except (TypeError, ValueError):
            return None
        for o in self.objects:
            if o.index == i:
                return o
        return None

    def find(
        self,
        query: str,
        *,
        min_score: float = 0.55,
        limit: int = 8,
    ) -> list[tuple[ScreenObject, float]]:
        """Rank index objects by semantic label match (local, zero tokens)."""
        q = str(query or "").strip()
        if not q:
            return []
        hint = _role_hint_in_query(q)
        scored: list[tuple[float, ScreenObject]] = []
        for obj in self.objects:
            base = score_ocr_label_match(q, obj.label) if obj.label.strip() else 0.0
            if base <= 0.0:
                continue
            score = base
            if hint and _role_matches_hint(obj.role, hint):
                score = min(1.0, score + 0.05)
            if obj.source == "ax":
                score = min(1.0, score + 0.01)
            if score >= min_score:
                scored.append((round(score, 4), obj))
        scored.sort(key=lambda pair: (pair[0], -pair[1].area), reverse=True)
        return [(obj, sc) for sc, obj in scored[: max(1, int(limit))]]

    def at(self, x: float, y: float) -> Optional[ScreenObject]:
        """Return the smallest indexed object containing the desktop point."""
        hits = [o for o in self.objects if o.contains(x, y)]
        if not hits:
            return None

        def _rank(o: ScreenObject) -> tuple[int, int, int]:
            labelled = 1 if (o.label or "").strip() else 0
            ax_first = 1 if o.source == "ax" else 0
            # smallest area wins; among equals prefer labelled AX objects
            return (o.area, -labelled, -ax_first)

        hits.sort(key=_rank)
        return hits[0]

    def badges(self, *, limit: int = 48) -> list[dict[str, Any]]:
        """Set-of-Mark style numbered payload for the model (index -> label/bounds)."""
        out: list[dict[str, Any]] = []
        for o in self.objects:
            if not (o.label or "").strip() and not _is_interactive_role(o.role):
                continue
            out.append(
                {
                    "index": o.index,
                    "id": o.id,
                    "label": o.label,
                    "role": o.role,
                    "bounds": o.bounds(),
                    "display_id": o.display_id,
                    "source": o.source,
                }
            )
            if len(out) >= max(1, int(limit)):
                break
        return out

    def to_payload(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "display_id": self.display_id,
            "bounds": self.bounds,
            "captured_at": self.captured_at,
            "build_ms": round(self.build_ms, 3),
            "object_count": len(self.objects),
            "objects": [o.to_dict() for o in self.objects],
        }


def build_screen_index(
    *,
    ax_elements: Sequence[Any] = (),
    ocr_boxes: Sequence[Mapping[str, Any]] = (),
    image_bounds: Optional[Mapping[str, int]] = None,
    display_id: str = "",
    revision: int = 1,
    captured_at: Optional[float] = None,
    include_unlabeled_ax: bool = False,
) -> ScreenIndex:
    """Fuse AX elements and normalized OCR boxes into a numbered ``ScreenIndex``.

    ``image_bounds`` is the desktop-point rectangle the OCR image spans; OCR
    boxes use normalized ``x``, ``y``, ``w``, ``h`` (0..1) within it, as produced
    by ``AneOcrGrounder.scan_image``.
    """
    t0 = time.monotonic()

    # --- AX objects (mutable dicts until OCR merging is done) ---
    raw_ax: list[dict[str, Any]] = []
    for el in ax_elements or ():
        try:
            role = str(getattr(el, "role", "") or "")
            label = str(getattr(el, "label", "") or "").strip()
            x = int(getattr(el, "x", 0) or 0)
            y = int(getattr(el, "y", 0) or 0)
            w = int(getattr(el, "width", 0) or 0)
            h = int(getattr(el, "height", 0) or 0)
            did = str(getattr(el, "display_id", "") or "") or str(display_id or "")
            owner = str(getattr(el, "owner", "") or "")
            tree_path = str(getattr(el, "tree_path", "") or "")
        except Exception:
            continue
        if w <= 0 or h <= 0:
            continue
        if not label and not include_unlabeled_ax and not _is_interactive_role(role):
            continue
        raw_ax.append(
            {
                "role": role,
                "label": label,
                "x": x,
                "y": y,
                "width": w,
                "height": h,
                "display_id": did,
                "owner": owner,
                "tree_path": tree_path,
                "confidence": 1.0,
            }
        )

    def _bounds_of(d: Mapping[str, Any]) -> tuple[int, int, int, int]:
        left = int(round(d["x"] - d["width"] / 2.0))
        top = int(round(d["y"] - d["height"] / 2.0))
        return left, top, left + int(d["width"]), top + int(d["height"])

    # --- OCR objects: merge into containing AX elements, else keep standalone ---
    raw_ocr: list[dict[str, Any]] = []
    ib = dict(image_bounds) if image_bounds else None
    if ib and ocr_boxes:
        bx, by = int(ib.get("x", 0)), int(ib.get("y", 0))
        bw, bh = max(1, int(ib.get("width", 1))), max(1, int(ib.get("height", 1)))
        for box in ocr_boxes or ():
            try:
                text = str(box.get("text") or "").strip()
                if not text:
                    continue
                nx = float(box.get("x", 0.0))
                ny = float(box.get("y", 0.0))
                nw = float(box.get("w", 0.0))
                nh = float(box.get("h", 0.0))
                conf = float(box.get("confidence", 0.95))
            except Exception:
                continue
            cx = bx + int(round((nx + nw * 0.5) * bw))
            cy = by + int(round((ny + nh * 0.5) * bh))
            ew = max(2, int(round(nw * bw)))
            eh = max(2, int(round(nh * bh)))
            # Find the smallest AX object whose rect contains the OCR box centre.
            host: Optional[dict[str, Any]] = None
            host_area = 0
            for d in raw_ax:
                l, t, r, b = _bounds_of(d)
                if l <= cx <= r and t <= cy <= b:
                    area = int(d["width"]) * int(d["height"])
                    if host is None or area < host_area:
                        host = d
                        host_area = area
            if host is not None:
                # Duplicate of an AX element: adopt OCR text when AX has no label.
                if not str(host["label"] or "").strip():
                    host["label"] = text
                continue
            raw_ocr.append(
                {
                    "role": "AXStaticText",
                    "label": text,
                    "x": cx,
                    "y": cy,
                    "width": ew,
                    "height": eh,
                    "display_id": str(display_id or ""),
                    "owner": "",
                    "tree_path": "",
                    "confidence": max(0.0, min(1.0, conf)),
                }
            )

    # --- Static text AX duplicates: same label and centre as another AX object ---
    merged: list[tuple[str, dict[str, Any]]] = [("ax", d) for d in raw_ax] + [("ocr", d) for d in raw_ocr]
    seen_sig: set[tuple[str, str, int, int]] = set()
    unique: list[tuple[str, dict[str, Any]]] = []
    for source, d in merged:
        sig = (
            str(d["role"]),
            _norm_label(d["label"]),
            int(round(d["x"] / 8.0)),
            int(round(d["y"] / 8.0)),
        )
        if sig in seen_sig:
            continue
        seen_sig.add(sig)
        unique.append((source, d))

    # Reading order: top-to-bottom (12 px bands) then left-to-right.
    unique.sort(key=lambda pair: (int(round((pair[1]["y"] - pair[1]["height"] / 2.0) / 12.0)), int(pair[1]["x"])))

    objects: list[ScreenObject] = []
    for idx, (source, d) in enumerate(unique, start=1):
        oid = _stable_object_id(source, str(d["role"]), str(d["label"]), str(d["display_id"]), int(d["x"]), int(d["y"]))
        objects.append(
            ScreenObject(
                id=oid,
                index=idx,
                role=str(d["role"]),
                label=str(d["label"]),
                x=int(d["x"]),
                y=int(d["y"]),
                width=int(d["width"]),
                height=int(d["height"]),
                display_id=str(d["display_id"]),
                owner=str(d["owner"]),
                source=source,
                confidence=float(d["confidence"]),
                tree_path=str(d["tree_path"]),
            )
        )

    return ScreenIndex(
        objects,
        bounds=ib,
        display_id=str(display_id or ""),
        revision=int(revision),
        captured_at=captured_at,
        build_ms=(time.monotonic() - t0) * 1000.0,
    )


def index_from_frame(
    frame: Any,
    *,
    displays: Sequence[Any] = (),
    image_bounds: Optional[Mapping[str, int]] = None,
    display_id: str = "",
    ax_elements: Sequence[Any] = (),
    revision: int = 1,
    ocr_grounder: Any = None,
    include_unlabeled_ax: bool = False,
) -> ScreenIndex:
    """Build a ``ScreenIndex`` from a captured frame: AX elements + local ANE OCR.

    The OCR call is local (Apple Neural Engine, 15-30 ms, $0) and silently
    skipped when the ANE OCR binary is unavailable.
    """
    ocr_boxes: list[Mapping[str, Any]] = []
    if frame is not None:
        try:
            from .ane_grounder import get_default_ane_grounder, is_ane_grounder_available

            if ocr_grounder is not None or is_ane_grounder_available():
                g = ocr_grounder or get_default_ane_grounder()
                ocr_boxes, _ms = g.scan_image(frame)
        except Exception as exc:
            logger.debug("screen_index OCR skipped: %s", exc)
    ib = image_bounds
    if ib is None and displays:
        try:
            from distr.gui.oracle.live_runtime import compute_union_bounds

            ib = compute_union_bounds(displays)
        except Exception:
            ib = None
    return build_screen_index(
        ax_elements=ax_elements,
        ocr_boxes=ocr_boxes,
        image_bounds=ib,
        display_id=display_id,
        revision=revision,
        include_unlabeled_ax=include_unlabeled_ax,
    )


# ---------------------------------------------------------------------------
# Hit-test (the real element under a desktop point)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HitElement:
    """The macOS AX element under a desktop point (``x`` / ``y`` are its centre)."""

    role: str = ""
    label: str = ""
    owner: str = ""
    subrole: str = ""
    pid: int = 0
    x: int = 0
    y: int = 0
    width: int = 0
    height: int = 0
    ancestors: tuple[tuple[str, str], ...] = ()

    def all_labels(self) -> list[str]:
        labels: list[str] = []
        if (self.label or "").strip():
            labels.append(self.label.strip())
        for _role, lab in self.ancestors:
            lab_s = (lab or "").strip()
            if lab_s and lab_s not in labels:
                labels.append(lab_s)
        return labels

    def to_dict(self) -> dict[str, Any]:
        return {
            "role": self.role,
            "label": self.label,
            "owner": self.owner,
            "subrole": self.subrole,
            "pid": self.pid,
            "x": self.x,
            "y": self.y,
            "width": self.width,
            "height": self.height,
            "ancestors": [{"role": r, "label": l} for r, l in self.ancestors],
        }


def _hit_attr(AS: Any, node: Any, name: str) -> Any:
    try:
        err, val = AS.AXUIElementCopyAttributeValue(node, name, None)
        return val if err == 0 else None
    except Exception:
        return None


def _hit_node_labels(AS: Any, node: Any) -> list[str]:
    out: list[str] = []
    for name in ("AXTitle", "AXDescription", "AXHelp", "AXValue", "AXPlaceholderValue"):
        v = _hit_attr(AS, node, name)
        if isinstance(v, str):
            s = v.strip()
            if s and len(s) <= 160 and s not in out:
                out.append(s)
    return out


def _hit_decode_bounds(AS: Any, node: Any, quartz_module: Any) -> Optional[tuple[int, int, int, int]]:
    pos = _hit_attr(AS, node, "AXPosition")
    size = _hit_attr(AS, node, "AXSize")
    if pos is None or size is None:
        return None
    Q = quartz_module
    if Q is None:
        try:
            import Quartz as Q  # type: ignore
        except Exception:
            return None
    try:
        ok_p, pt = Q.AXValueGetValue(pos, Q.kAXValueCGPointType, None)
        ok_s, sz = Q.AXValueGetValue(size, Q.kAXValueCGSizeType, None)
    except Exception:
        return None
    if not (ok_p and ok_s):
        return None
    try:
        return int(pt.x), int(pt.y), int(sz.width), int(sz.height)
    except Exception:
        return None


def hit_test_point(
    x: float,
    y: float,
    *,
    ax_module: Any = None,
    appkit_module: Any = None,
    quartz_module: Any = None,
    max_ancestors: int = 6,
) -> Optional[HitElement]:
    """Return the AX element under desktop point ``(x, y)``, or ``None``.

    Runs via ``AXUIElementCopyElementAtPosition`` on the system-wide element —
    typically well under 2 ms and zero cloud tokens.  Ancestors are included so
    a hit on a static-text child still identifies the owning button/row/tab.
    """
    AS = ax_module
    if AS is None:
        if sys.platform != "darwin":
            return None
        try:
            import ApplicationServices as AS  # type: ignore
        except Exception:
            return None
    try:
        trusted = getattr(AS, "AXIsProcessTrusted", None)
        if callable(trusted) and not bool(trusted()):
            return None
        sys_el = AS.AXUIElementCreateSystemWide()
        err, elem = AS.AXUIElementCopyElementAtPosition(sys_el, float(x), float(y), None)
    except Exception:
        return None
    if err != 0 or elem is None:
        return None

    role = str(_hit_attr(AS, elem, "AXRole") or "")
    subrole = str(_hit_attr(AS, elem, "AXSubrole") or "")
    labels = _hit_node_labels(AS, elem)
    label = labels[0] if labels else ""

    pid = 0
    try:
        get_pid = getattr(AS, "AXUIElementGetPid", None)
        if callable(get_pid):
            perr, pval = get_pid(elem, None)
            if perr == 0 and pval:
                pid = int(pval)
    except Exception:
        pid = 0

    owner = ""
    if pid:
        A = appkit_module
        if A is None:
            try:
                import AppKit as A  # type: ignore
            except Exception:
                A = None
        if A is not None:
            try:
                app = A.NSRunningApplication.runningApplicationWithProcessIdentifier_(int(pid))
                if app is not None:
                    owner = str(app.localizedName() or "")
            except Exception:
                owner = ""

    ancestors: list[tuple[str, str]] = []
    node = elem
    seen: set[int] = set()
    for _ in range(max(0, int(max_ancestors))):
        try:
            parent = _hit_attr(AS, node, "AXParent")
        except Exception:
            parent = None
        if parent is None or id(parent) in seen:
            break
        seen.add(id(parent))
        prole = str(_hit_attr(AS, parent, "AXRole") or "")
        plabels = _hit_node_labels(AS, parent)
        if plabels:
            for pl in plabels:
                ancestors.append((prole, pl))
        elif prole:
            ancestors.append((prole, ""))
        node = parent

    cx = cy = width = height = 0
    rect = _hit_decode_bounds(AS, elem, quartz_module)
    if rect is not None:
        rx, ry, rw, rh = rect
        width, height = rw, rh
        cx, cy = rx + rw // 2, ry + rh // 2

    return HitElement(
        role=role,
        label=label,
        owner=owner,
        subrole=subrole,
        pid=pid,
        x=cx,
        y=cy,
        width=width,
        height=height,
        ancestors=tuple(ancestors),
    )


# ---------------------------------------------------------------------------
# Lock-On
# ---------------------------------------------------------------------------


def _hit_role_compatible(obj_role: str, hit_role: str) -> bool:
    a = (obj_role or "").lower()
    b = (hit_role or "").lower()
    if not a or not b:
        return False
    if a == b:
        return True
    if any(t in b for t in _TEXT_LIKE_ROLE_HINTS) and any(c in a for c in _CONTROL_ROLE_HINTS):
        return True
    if any(t in a for t in _TEXT_LIKE_ROLE_HINTS) and any(c in b for c in _CONTROL_ROLE_HINTS):
        return True
    return False


def hit_matches_object(
    obj: ScreenObject,
    hit: Optional[HitElement],
    *,
    min_label_score: float = 0.72,
) -> tuple[bool, float]:
    """Decide whether the AX element under the cursor is (part of) ``obj``."""
    if hit is None:
        return False, 0.0
    obj_label = (obj.label or "").strip()
    hit_label = (hit.label or "").strip()
    best = 0.0
    if obj_label:
        for lab in hit.all_labels():
            s = score_ocr_label_match(obj_label, lab)
            if s > best:
                best = s
    if best >= min_label_score:
        return True, round(min(1.0, best), 3)

    # Geometry: the hit element's centre lies inside the object's own bounds.
    hit_in_obj = obj.width > 0 and obj.height > 0 and obj.contains(hit.x, hit.y)
    if hit_in_obj and (not hit_label or not obj_label or _hit_role_compatible(obj.role, hit.role)):
        return True, round(max(best, 0.8), 3)

    # Geometry the other way: the object sits inside the hit element's larger rect
    # (e.g. label text inside a row/button, or a container reported as the hit).
    if hit.width > 0 and hit.height > 0:
        h_left = hit.x - hit.width // 2
        h_top = hit.y - hit.height // 2
        obj_in_hit = h_left <= obj.x <= h_left + hit.width and h_top <= obj.y <= h_top + hit.height
        if obj_in_hit and (not hit_label or not obj_label) and (not obj_label or _hit_role_compatible(obj.role, hit.role) or best >= 0.5):
            return True, round(max(best, 0.75), 3)

    return False, round(best, 3)


def _probe_points(obj: ScreenObject, max_probes: int) -> list[tuple[int, int]]:
    """Candidate points inside the object's bounds, centre first, then an inner lattice."""
    pts: list[tuple[int, int]] = [(int(obj.x), int(obj.y))]
    limit = max(1, int(max_probes))
    if limit <= 1 or obj.width <= 1 or obj.height <= 1:
        return pts[:limit]
    fractions = (
        (0.5, 0.5),
        (0.5, 0.30),
        (0.5, 0.70),
        (0.30, 0.5),
        (0.70, 0.5),
        (0.25, 0.25),
        (0.75, 0.25),
        (0.25, 0.75),
        (0.75, 0.75),
    )
    left = obj.left
    top = obj.top
    for fx, fy in fractions:
        px = int(round(left + fx * obj.width))
        py = int(round(top + fy * obj.height))
        if (px, py) not in pts:
            pts.append((px, py))
        if len(pts) >= limit:
            break
    return pts


@dataclass(frozen=True)
class LockResult:
    """Outcome of a pre-click hit-test lock attempt."""

    x: int
    y: int
    status: str  # "matched" | "unverified" | "mismatch"
    original: tuple[int, int] = (0, 0)
    identity_score: float = 0.0
    probes: int = 0
    ms: float = 0.0
    moved: bool = False
    hit: Optional[HitElement] = None
    detail: str = ""

    @property
    def matched(self) -> bool:
        return self.status == "matched"

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "x": int(self.x),
            "y": int(self.y),
            "original_x": int(self.original[0]),
            "original_y": int(self.original[1]),
            "moved": bool(self.moved),
            "identity_score": round(float(self.identity_score), 3),
            "probes": int(self.probes),
            "ms": round(float(self.ms), 3),
            "detail": self.detail,
            "hit": self.hit.to_dict() if self.hit is not None else None,
        }


def lock_on_object(
    obj: ScreenObject,
    *,
    hit_test: Optional[Callable[[int, int], Optional[HitElement]]] = None,
    probe: bool = True,
    max_probes: int = 9,
    min_label_score: float = 0.72,
) -> LockResult:
    """Verify (and if needed, re-aim) a click point onto ``obj`` via local hit-test.

    - ``matched``: an element under the point (or a micro-probe point inside the
      object's own bounds) is the target object; the returned ``x`` / ``y`` is
      that point (micro-moved when the centre missed).
    - ``unverified``: no AX element exists under any point (the app exposes no
      accessibility at this location) — the original point is returned as-is.
    - ``mismatch``: AX works here but nothing under the target's bounds matches
      it — the original point is returned, with the hit element reported so the
      caller can decide whether to abort or proceed.
    """
    fn = hit_test if hit_test is not None else hit_test_point
    t0 = time.monotonic()
    original = (int(obj.x), int(obj.y))
    pts = _probe_points(obj, max_probes if probe else 1)

    probes = 0
    centre_hit: Optional[HitElement] = None
    best: Optional[tuple[float, int, int, HitElement]] = None

    for i, (px, py) in enumerate(pts):
        probes += 1
        try:
            hit = fn(int(px), int(py))
        except Exception:
            hit = None
        if i == 0:
            centre_hit = hit
            if hit is None:
                ms = (time.monotonic() - t0) * 1000.0
                return LockResult(
                    x=original[0],
                    y=original[1],
                    status="unverified",
                    original=original,
                    probes=probes,
                    ms=ms,
                    detail="no AX element under target point (accessibility unavailable here)",
                )
        if hit is None:
            continue
        ok, score = hit_matches_object(obj, hit, min_label_score=min_label_score)
        if ok:
            ms = (time.monotonic() - t0) * 1000.0
            moved = (px, py) != original
            detail = f"hit {hit.role} {hit.label!r}".strip()
            if moved:
                detail += f" (re-aimed from {original[0]},{original[1]})"
            return LockResult(
                x=int(px),
                y=int(py),
                status="matched",
                original=original,
                identity_score=score,
                probes=probes,
                ms=ms,
                moved=moved,
                hit=hit,
                detail=detail,
            )
        if best is None or score > best[0]:
            best = (score, int(px), int(py), hit)

    ms = (time.monotonic() - t0) * 1000.0
    hit_for_report = centre_hit if centre_hit is not None else (best[3] if best else None)
    best_score = float(best[0]) if best else 0.0
    seen = f"{hit_for_report.role} {hit_for_report.label!r}".strip() if hit_for_report is not None else "none"
    return LockResult(
        x=original[0],
        y=original[1],
        status="mismatch",
        original=original,
        identity_score=best_score,
        probes=probes,
        ms=ms,
        hit=hit_for_report,
        detail=f"AX hit mismatch: element under target is {seen}, not {obj.label!r}",
    )


def lock_resolved_target(
    found: Any,
    *,
    hit_test: Optional[Callable[[int, int], Optional[HitElement]]] = None,
    probe: bool = True,
    max_probes: int = 9,
    min_label_score: float = 0.72,
) -> tuple[dict[str, Any], tuple[int, int]]:
    """Lock a ``ResolvedTarget``-like object onto its real AX element before dispatch.

    Returns ``(lock_info_dict, (x, y))`` where ``(x, y)`` is the point to click
    (the original point unless the lock re-aimed it to a matching element).
    """
    via = str(getattr(found, "via", "") or "")
    source = "ax" if via in ("ax", "tree", "ref") else (via or "vision")
    obj = ScreenObject(
        id="target",
        index=1,
        role=str(getattr(found, "role", "") or ""),
        label=str(getattr(found, "label", "") or ""),
        x=int(getattr(found, "x", 0) or 0),
        y=int(getattr(found, "y", 0) or 0),
        width=int(getattr(found, "width", 0) or 0),
        height=int(getattr(found, "height", 0) or 0),
        display_id=str(getattr(found, "display_id", "") or ""),
        owner=str(getattr(found, "owner", "") or ""),
        source=source,
        tree_path=str(getattr(found, "tree_path", "") or ""),
    )
    res = lock_on_object(
        obj,
        hit_test=hit_test,
        probe=probe,
        max_probes=max_probes,
        min_label_score=min_label_score,
    )
    info = res.to_dict()
    info["label"] = obj.label
    info["role"] = obj.role
    return info, (int(res.x), int(res.y))


# ---------------------------------------------------------------------------
# Set-of-Mark badges (Pillar B)
# ---------------------------------------------------------------------------


def _badge_font(size: int = 13) -> Any:
    """A small legible font for badge numbers (falls back to PIL's default)."""
    from PIL import ImageFont

    for path in (
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ):
        try:
            return ImageFont.truetype(path, size)
        except Exception:
            continue
    try:
        return ImageFont.load_default()
    except Exception:
        return None


def render_index_badges(
    image: Any,
    index: ScreenIndex,
    *,
    image_bounds: Optional[Mapping[str, int]] = None,
    max_badges: int = 48,
) -> Any:
    """Return a copy of ``image`` with numbered Set-of-Mark badges drawn on each indexed object.

    ``image_bounds`` is the desktop-point rectangle the image spans (the union
    of shared displays).  Each badge sits at the object's left edge, vertically
    centred on it, so it does not cover the target's own label.  The input
    image is never mutated.
    """
    from PIL import ImageDraw

    bounds = dict(image_bounds) if image_bounds else dict(index.bounds or {})
    if not bounds or not bounds.get("width") or not bounds.get("height"):
        return image
    try:
        img = image.convert("RGB").copy()
        imw, imh = img.size
    except Exception:
        return image
    if imw <= 0 or imh <= 0:
        return image
    sx = imw / float(max(1, int(bounds["width"])))
    sy = imh / float(max(1, int(bounds["height"])))
    bx, by = int(bounds.get("x", 0)), int(bounds.get("y", 0))
    try:
        draw = ImageDraw.Draw(img)
    except Exception:
        return image
    font = _badge_font(13)
    radius = 10
    drawn = 0
    limit = max(0, int(max_badges))
    for o in index.objects:
        if drawn >= limit:
            break
        if not (o.label or "").strip() and not _is_interactive_role(o.role):
            continue
        px = (o.left - bx) * sx
        py = (o.y - by) * sy
        if px < -radius or py < -radius or px > imw + radius or py > imh + radius:
            continue
        cx = max(radius, min(imw - radius - 1, int(round(px))))
        cy = max(radius, min(imh - radius - 1, int(round(py))))
        try:
            draw.ellipse(
                (cx - radius, cy - radius, cx + radius, cy + radius),
                fill=(250, 204, 21),
                outline=(17, 24, 39),
                width=2,
            )
            txt = str(o.index)
            if font is not None:
                try:
                    tw = draw.textlength(txt, font=font)
                except Exception:
                    tw = len(txt) * 7.0
                draw.text((cx - tw / 2.0, cy - 8), txt, fill=(17, 24, 39), font=font)
            else:
                draw.text((cx - 4, cy - 6), txt, fill=(17, 24, 39))
        except Exception:
            continue
        drawn += 1
    return img


class BadgeRegistry:
    """Thread-safe holder for the latest ScreenIndex whose badges were drawn on the streamed frame.

    The frame stream publishes each indexed frame here; tool calls that arrive
    with ``badge=N`` look the number up in the most recent frame only (bounded
    by ``max_age_s``) so a stale badge number can never click a moved target.
    """

    def __init__(self, *, max_age_s: float = 20.0) -> None:
        self._lock = threading.Lock()
        self._index: Optional[ScreenIndex] = None
        self._revision = 0
        self._published_at = 0.0
        self._max_age_s = max(1.0, float(max_age_s))

    @property
    def max_age_s(self) -> float:
        return self._max_age_s

    def publish(self, index: ScreenIndex) -> int:
        """Publish a freshly indexed frame; returns the monotonic revision number."""
        with self._lock:
            self._revision += 1
            try:
                index.revision = self._revision
            except Exception:
                pass
            self._index = index
            self._published_at = time.monotonic()
            return self._revision

    def current(self) -> Optional[tuple[ScreenIndex, int]]:
        with self._lock:
            if self._index is None:
                return None
            return self._index, self._revision

    def lookup(
        self,
        badge: Any,
        *,
        max_age_s: Optional[float] = None,
    ) -> Optional[tuple[ScreenObject, int]]:
        """Resolve a badge number against the most recent published frame."""
        try:
            n = int(str(badge).strip().lstrip("#"))
        except (TypeError, ValueError):
            return None
        age_limit = self._max_age_s if max_age_s is None else float(max_age_s)
        with self._lock:
            idx = self._index
            rev = self._revision
            age = time.monotonic() - self._published_at
        if idx is None or age > max(0.0, age_limit):
            return None
        obj = idx.get_by_index(n)
        if obj is None:
            return None
        return obj, rev

    def clear(self) -> None:
        with self._lock:
            self._index = None
