"""Display discovery, macOS foreground/scroll inspectors, and near-miss targeting helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import os
import sys
from typing import Any, Optional

from distr.core.agent.services.live.diagnostic_log import RunGoal
from distr.core.agent.services.live.target_resolver import (
    AXElement,
    LiveTargetResolver,
    ResolvedTarget,
    _norm_words,
)
from distr.gui.oracle.live_display_mapping import _display_containing_point
from distr.gui.oracle.live_panel import LiveDisplayOption, discover_displays

logger = logging.getLogger(__name__)

def _discover_actuator_displays() -> tuple[LiveDisplayOption, ...]:
    """Discover attached displays via Qt when a QApplication exists, or via Quartz when headless."""
    qt_disps = tuple(discover_displays() or ())
    if qt_disps:
        return qt_disps
    if sys.platform != "darwin":
        return ()
    try:
        import Quartz as Q  # type: ignore

        err, ids, count = Q.CGGetActiveDisplayList(16, None, None)
        if err != 0 or not ids:
            return ()
        main_id = int(Q.CGMainDisplayID())
        out: list[LiveDisplayOption] = []
        for idx, raw_did in enumerate(list(ids)[: int(count or 0)]):
            did = int(raw_did)
            b = Q.CGDisplayBounds(did)
            w_pt = max(1, int(round(float(b.size.width))))
            h_pt = max(1, int(round(float(b.size.height))))
            x_pt = int(round(float(b.origin.x)))
            y_pt = int(round(float(b.origin.y)))
            scale = 1.0
            try:
                mode = Q.CGDisplayCopyDisplayMode(did)
                if mode is not None:
                    px_w = float(Q.CGDisplayModeGetPixelWidth(mode) or w_pt)
                    if w_pt > 0 and px_w >= w_pt:
                        scale = round(px_w / float(w_pt), 2) or 1.0
            except Exception:
                pass
            out.append(
                LiveDisplayOption(
                    display_id=str(did),
                    name=f"Display {idx + 1} [id {did}]",
                    width=w_pt,
                    height=h_pt,
                    x=x_pt,
                    y=y_pt,
                    is_primary=(did == main_id),
                    scale_factor=scale,
                )
            )
        return tuple(out)
    except Exception:
        return ()
VALID_ACTUATOR_STATUSES = frozenset({
    "acted_verified",
    "acted_unverified",
    "unverified",
    "vision_unavailable",
    "refused_ambiguous",
    "refused_missing",
    "refused_disagreement",
    "refused_goal_violation",
    "refused_vision_empty",
    "refused_budget_exceeded",
    "interrupted_by_user",
})

_MUTATING_VERBS = frozenset({
    "click",
    "double",
    "double_click",
    "right",
    "right_click",
    "type",
    "type_text",
    "fill",
    "key",
    "press",
    "press_keys",
    "scroll",
    "drag",
    "drag_to",
    "navigate",
    "activate_browser_tab",
    "select_browser_tab",
    "launch_app",
    "focus_window",
})

_POINTER_TARGET_REQUIRED_VERBS = frozenset({
    "click",
    "double",
    "double_click",
    "right",
    "right_click",
    "move",
    "hover",
    "fill",
})

_MODAL_ROLES = frozenset({"AXSheet", "AXDialog"})
_MODAL_SUBROLES = frozenset({"AXSheet", "AXDialog", "AXSystemDialog", "AXModalDialog", "AXAlert"})


def _normalize_ref_id(ref_val: Any) -> str:
    raw = str(ref_val or "").strip()
    if not raw:
        return ""
    if raw.startswith("@"):
        return raw
    return f"@{raw}"


def _format_bounds(x: int, y: int, width: int, height: int) -> dict[str, int]:
    w = max(0, int(width))
    h = max(0, int(height))
    left = int(x - w // 2) if w > 0 else int(x)
    top = int(y - h // 2) if h > 0 else int(y)
    return {
        "x": left,
        "y": top,
        "center_x": int(x),
        "center_y": int(y),
        "width": w,
        "height": h,
    }


def _coerce_strict_goal(goal_input: Any, *, allow_desktop_control: bool = True) -> RunGoal:
    """Build an immutable RunGoal without inventing prohibitions the operator did not state."""
    if isinstance(goal_input, RunGoal):
        return goal_input

    if isinstance(goal_input, Mapping):
        verb = str(goal_input.get("verb") or ("collaborate" if allow_desktop_control else "read_only")).strip().lower()
        target = str(goal_input.get("target") or "shared_displays").strip()
        succ = str(
            goal_input.get("success_condition")
            or (f"{verb} {target} verified on screen" if target != "shared_displays" else "Requested outcome verified on shared displays")
        ).strip()
        raw_prohibited = goal_input.get("prohibited_actions")
        explicit_p: list[str] = []
        if isinstance(raw_prohibited, Sequence) and not isinstance(raw_prohibited, (str, bytes)):
            for item in raw_prohibited:
                s = str(item or "").strip().lower()
                if s and s not in explicit_p:
                    explicit_p.append(s)
        if not allow_desktop_control:
            for act in ("click", "type", "key", "scroll", "navigate", "drag"):
                if act not in explicit_p:
                    explicit_p.append(act)
        raw_req = str(goal_input.get("raw_request") or f"{verb} {target}").strip()
        return RunGoal(
            verb=verb,
            target=target,
            success_condition=succ,
            prohibited_actions=tuple(explicit_p),
            raw_request=raw_req,
        )

    return RunGoal.from_input(goal_input, allow_desktop_control=allow_desktop_control)


def default_macos_foreground_inspector(displays: Sequence[Any] = ()) -> dict[str, Any]:
    """Inspect live macOS frontmost app, focused window title, and any modal/sheet blocker."""
    out: dict[str, Any] = {
        "frontmost_owner": "",
        "window_title": "",
        "pid": 0,
        "window_id": 0,
        "modal_surface": "",
        "modal_owner": "",
    }
    if sys.platform != "darwin":
        return out
    try:
        import AppKit  # type: ignore
        import ApplicationServices as AS  # type: ignore
        import Quartz as Q  # type: ignore
    except Exception:
        return out

    own_pid = os.getpid()
    front_pid = 0
    front_name = ""
    try:
        front = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
        if front is not None:
            fpid = int(front.processIdentifier())
            if fpid and fpid != own_pid:
                front_pid = fpid
                front_name = str(front.localizedName() or "").strip()
    except Exception:
        pass

    # Inspect Quartz top visible windows (layer 0 + modal/alert layers)
    try:
        wins = Q.CGWindowListCopyWindowInfo(
            Q.kCGWindowListOptionOnScreenOnly | Q.kCGWindowListExcludeDesktopElements,
            Q.kCGNullWindowID,
        ) or []
        for w in wins:
            pid = int(w.get("kCGWindowOwnerPID") or 0)
            if not pid or pid == own_pid:
                continue
            layer = int(w.get("kCGWindowLayer", 0) or 0)
            owner = str(w.get("kCGWindowOwnerName") or "").strip()
            wname = str(w.get("kCGWindowName") or "").strip()
            b = w.get("kCGWindowBounds") or {}
            bw, bh = float(b.get("Width", 0)), float(b.get("Height", 0))
            if bw < 40 or bh < 30:
                continue
            if displays:
                cx = int(float(b.get("X", 0)) + bw / 2.0)
                cy = int(float(b.get("Y", 0)) + bh / 2.0)
                if _display_containing_point(displays, cx, cy) is None:
                    continue
            if layer > 0 and owner in ("SecurityAgent", "UserNotificationCenter", "CoreServicesUIAgent", "System Events"):
                out["modal_surface"] = f"{owner}: {wname or 'System dialog'}"
                out["modal_owner"] = owner
            if out["pid"] == 0 and layer == 0:
                out["pid"] = pid
                out["window_id"] = int(w.get("kCGWindowNumber") or 0)
                out["frontmost_owner"] = owner or front_name
                out["window_title"] = wname
    except Exception:
        pass

    if front_name and not out["frontmost_owner"]:
        out["frontmost_owner"] = front_name
        out["pid"] = front_pid

    # Check AXFocusedWindow title + modal AXSheet / AXDialog children on the frontmost PID
    target_pid = out["pid"] or front_pid
    if target_pid:
        try:
            def _attr(node: Any, name: str) -> Any:
                err, val = AS.AXUIElementCopyAttributeValue(node, name, None)
                return val if err == 0 else None

            app_el = AS.AXUIElementCreateApplication(int(target_pid))
            fwin = _attr(app_el, "AXFocusedWindow")
            if fwin is None:
                awins = _attr(app_el, "AXWindows") or []
                fwin = awins[0] if awins else None
            if fwin is not None:
                ax_title = str(_attr(fwin, "AXTitle") or "").strip()
                if ax_title and not out["window_title"]:
                    out["window_title"] = ax_title
                subrole = str(_attr(fwin, "AXSubrole") or "").strip()
                role = str(_attr(fwin, "AXRole") or "").strip()
                if role in _MODAL_ROLES or subrole in _MODAL_SUBROLES:
                    out["modal_surface"] = f"{out['frontmost_owner']} {subrole or role}: {ax_title or 'Modal dialog'}"
                    out["modal_owner"] = out["frontmost_owner"]
                else:
                    for ch in list(_attr(fwin, "AXChildren") or ())[:40]:
                        c_role = str(_attr(ch, "AXRole") or "").strip()
                        c_sub = str(_attr(ch, "AXSubrole") or "").strip()
                        if c_role in _MODAL_ROLES or c_sub in _MODAL_SUBROLES:
                            c_title = str(_attr(ch, "AXTitle") or _attr(ch, "AXDescription") or "Sheet").strip()
                            out["modal_surface"] = f"{out['frontmost_owner']} {c_role or c_sub}: {c_title}"
                            out["modal_owner"] = out["frontmost_owner"]
                            break
        except Exception:
            pass

    return out


def default_macos_scroll_inspector(pid: int) -> dict[str, bool]:
    """Inspect whether the focused window of ``pid`` exposes a scrollable AXScrollArea / AXWebArea."""
    default = {"scrollable": False, "can_scroll_down": False, "can_scroll_up": False}
    if sys.platform != "darwin" or not pid:
        return default
    try:
        import ApplicationServices as AS  # type: ignore

        def _attr(node: Any, name: str) -> Any:
            err, val = AS.AXUIElementCopyAttributeValue(node, name, None)
            return val if err == 0 else None

        app_el = AS.AXUIElementCreateApplication(int(pid))
        wins = _attr(app_el, "AXWindows") or []
        if not wins:
            return default
        stack = [wins[0]]
        visited = 0
        while stack and visited < 160:
            node = stack.pop()
            visited += 1
            role = str(_attr(node, "AXRole") or "")
            if role in ("AXScrollArea", "AXWebArea"):
                vbar = _attr(node, "AXVerticalScrollBar")
                if vbar is not None:
                    val = _attr(vbar, "AXValue")
                    try:
                        fval = float(val)
                        return {
                            "scrollable": True,
                            "can_scroll_down": fval < 0.99,
                            "can_scroll_up": fval > 0.01,
                        }
                    except (TypeError, ValueError):
                        return {"scrollable": True, "can_scroll_down": True, "can_scroll_up": True}
                if role == "AXWebArea":
                    return {"scrollable": True, "can_scroll_down": True, "can_scroll_up": True}
            for ch in list(_attr(node, "AXChildren") or ())[:40]:
                stack.append(ch)
    except Exception:
        pass
    return default


def find_near_misses(
    elements: Sequence[AXElement],
    query: str,
    resolver: LiveTargetResolver,
    *,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Return top partial/prefix AX near-misses (registered as @tN refs) when strict matching misses."""
    q_words = [w for w in _norm_words(query) if len(w) >= 2]
    if not q_words:
        return []
    q_joined = "".join(q_words)
    scored: list[tuple[float, AXElement]] = []
    for el in elements:
        if not el.label.strip():
            continue
        ew = _norm_words(el.label)
        ej = "".join(ew)
        if not ew:
            continue
        overlap = 0.0
        for qw in q_words:
            if any(qw == x for x in ew):
                overlap += 1.0
            elif any(x.startswith(qw[:3]) or qw.startswith(x[:3]) for x in ew if len(x) >= 3 and len(qw) >= 3):
                overlap += 0.6
            elif len(qw) >= 3 and (qw in ej or (len(ej) >= 4 and ej in q_joined)):
                overlap += 0.55
        if overlap <= 0.0:
            continue
        sc = round(overlap / float(len(q_words)), 3)
        if el.is_frontmost:
            sc = round(sc + 0.15, 3)
        scored.append((sc, el))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    results: list[dict[str, Any]] = []
    seen_labels: set[tuple[str, str, int, int]] = set()
    for sc, el in scored:
        sig = (el.role, el.label.strip().lower(), int(el.x) // 16, int(el.y) // 16)
        if sig in seen_labels:
            continue
        seen_labels.add(sig)
        tpath = el.tree_path or f"{el.owner or 'App'} > {el.role}[{el.label!r}]"
        rt = ResolvedTarget(
            x=int(el.x),
            y=int(el.y),
            label=el.label,
            via="ax",
            role=el.role,
            display_id=str(el.display_id),
            score=sc,
            width=int(el.width),
            height=int(el.height),
            tree_path=tpath,
            match_status="unique",
            candidate_count=1,
            origin_via="ax",
        )
        ref = resolver.register_ref(rt)
        results.append({
            "ref_id": f"@{ref}",
            "label": el.label,
            "role": el.role,
            "tree_path": tpath,
            "bounds": _format_bounds(el.x, el.y, el.width, el.height),
            "display_id": str(el.display_id),
            "score": sc,
        })
        if len(results) >= limit:
            break
    return results
