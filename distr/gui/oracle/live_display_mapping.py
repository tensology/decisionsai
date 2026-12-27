"""Display coordinate mapping and pointer confinement helpers for Basejump Live."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
from typing import Any, Optional

from distr.gui.oracle.live_panel import LiveDisplayOption


class PointerConfinementError(ValueError):
    """Raised when a pointer action cannot be safely confined to the pinned display."""


_RAW_COORD_KEYS: frozenset[str] = frozenset(
    {"x", "y", "from_x", "from_y", "to_x", "to_y", "screen_x", "screen_y", "abs_x", "abs_y", "pixel_x", "pixel_y"}
)
_POINT_REQUIRED_TOOLS: frozenset[str] = frozenset(
    {"click", "double_click", "right_click", "mouse_move", "move", "hover", "point"}
)
_DRAG_TOOLS: frozenset[str] = frozenset({"drag", "drag_to"})
_SCROLL_TOOLS: frozenset[str] = frozenset({"scroll"})
_POINTER_TOOLS: frozenset[str] = _POINT_REQUIRED_TOOLS | _DRAG_TOOLS | _SCROLL_TOOLS
_CLICK_TOOLS: frozenset[str] = frozenset({"click", "double_click", "right_click"})
_KEYBOARD_TOOLS: frozenset[str] = frozenset({"type_text", "press_keys"})
_AGENT_KEYBOARD_GRACE_S = 0.35


def _parse_unit_norm(value: Any, name: str) -> float:
    """Validate a strict normalized coordinate in [0.0, 1.0]; reject bools, NaN, inf, out-of-range."""
    if isinstance(value, bool) or value is None:
        raise PointerConfinementError(f"Invalid coordinate {name!r}: must be a finite number in [0.0, 1.0].")
    try:
        f = float(value)
    except (TypeError, ValueError) as exc:
        raise PointerConfinementError(f"Invalid coordinate {name!r}: not numeric.") from exc
    if not math.isfinite(f) or f < 0.0 or f > 1.0:
        raise PointerConfinementError(f"Coordinate {name!r}={f!r} is outside [0.0, 1.0].")
    return f


def _validate_display_mapping(
    display: Optional[LiveDisplayOption],
    *,
    screenshot_size: Optional[tuple[int, int]] = None,
) -> tuple[int, int, int, int, float]:
    """Validate pinned display point bounds and Retina scale factor; fail closed if unknown."""
    if display is None:
        raise PointerConfinementError("No pinned display selected; refusing pointer action.")
    try:
        bx, by = int(display.x), int(display.y)
        bw, bh = int(display.width), int(display.height)
    except (TypeError, ValueError) as exc:
        raise PointerConfinementError("Pinned display bounds are invalid.") from exc
    if bw <= 0 or bh <= 0:
        raise PointerConfinementError("Pinned display dimensions must be positive.")

    sf = getattr(display, "scale_factor", None)
    if sf is None or isinstance(sf, bool):
        raise PointerConfinementError("Unknown display scale_factor; refusing pointer action (fail closed).")
    try:
        scale = float(sf)
    except (TypeError, ValueError) as exc:
        raise PointerConfinementError("Invalid display scale_factor.") from exc
    if not math.isfinite(scale) or scale < 0.5 or scale > 4.0:
        raise PointerConfinementError(f"Unsupported display scale_factor {scale!r}; refusing pointer action.")

    if screenshot_size is not None:
        sw, sh = int(screenshot_size[0]), int(screenshot_size[1])
        if sw <= 0 or sh <= 0:
            raise PointerConfinementError("Invalid screenshot dimensions; refusing pointer action.")
        expected_pw = bw * scale
        expected_ph = bh * scale
        # Accept native pixel dimensions OR proportionally downscaled frames matching display aspect ratio.
        display_aspect = bw / float(bh)
        shot_aspect = sw / float(sh)
        if abs(display_aspect - shot_aspect) > 0.03:
            raise PointerConfinementError(
                f"Screenshot aspect ({sw}x{sh}) does not match pinned display ({bw}x{bh} @ {scale}x)."
            )
        if sw > expected_pw + 2 or sh > expected_ph + 2:
            raise PointerConfinementError(
                f"Screenshot size ({sw}x{sh}) exceeds pinned display native pixels ({expected_pw:.0f}x{expected_ph:.0f})."
            )

    return bx, by, bw, bh, scale


def map_action_to_pinned_display(
    tool_name: str,
    args: Mapping[str, Any],
    display: Optional[LiveDisplayOption],
    *,
    screenshot_size: Optional[tuple[int, int]] = None,
) -> dict[str, Any]:
    """Strictly confine pointer actions to ``display`` desktop points and native pixels.

    - Rejects raw coordinate overrides (x/y/from_x/to_x/screen_x/abs_x/pixel_x).
    - Rejects missing, partial, non-finite, boolean, or out-of-range ([0, 1]) coordinates.
    - Validates Retina/mixed-scale display bounds and fails closed when scale or mapping is unknown.
    - Keyboard/non-pointer tools pass through with display metadata attached (keyboard focus is OS-global).
    """
    tool = (tool_name or "").strip().lower()
    raw = dict(args or {})

    if tool not in _POINTER_TOOLS:
        # Non-pointer tools (type_text, press_keys, launch_app, focus_window, annotate_screen, clear_annotations)
        if display is not None:
            raw["display_id"] = display.display_id
        return raw

    # Reject any raw/unnormalized coordinate keys on pointer tools
    forbidden = _RAW_COORD_KEYS.intersection(raw.keys())
    if forbidden:
        raise PointerConfinementError(
            f"Raw coordinate keys {sorted(forbidden)} are forbidden on pointer action {tool!r}; use normalized [0, 1] coordinates."
        )

    bx, by, bw, bh, scale = _validate_display_mapping(display, screenshot_size=screenshot_size)
    pw = max(1, round(bw * scale))
    ph = max(1, round(bh * scale))

    def _to_point_and_pixel(nx: float, ny: float) -> tuple[int, int, int, int]:
        # Derive native screenshot pixel first (uniform binning over [0, 1]), then
        # derive the containing desktop point directly from that pixel so point and
        # pixel targets never diverge under round-half-to-even or mixed scales.
        px_px = min(pw - 1, max(0, int(math.floor(nx * pw))))
        py_px = min(ph - 1, max(0, int(math.floor(ny * ph))))
        px_pt = bx + min(bw - 1, max(0, int(math.floor(px_px / scale))))
        py_pt = by + min(bh - 1, max(0, int(math.floor(py_px / scale))))
        return px_pt, py_pt, px_px, py_px

    mapped = dict(raw)

    if tool in _POINT_REQUIRED_TOOLS:
        if "norm_x" not in raw or "norm_y" not in raw:
            raise PointerConfinementError(f"Pointer action {tool!r} requires both norm_x and norm_y.")
        nx = _parse_unit_norm(raw["norm_x"], "norm_x")
        ny = _parse_unit_norm(raw["norm_y"], "norm_y")
        x_pt, y_pt, x_px, y_px = _to_point_and_pixel(nx, ny)
        mapped["norm_x"] = nx
        mapped["norm_y"] = ny
        mapped["x"] = x_pt
        mapped["y"] = y_pt
        mapped["pixel_x"] = x_px
        mapped["pixel_y"] = y_px
    elif tool in _DRAG_TOOLS:
        req = ("from_norm_x", "from_norm_y", "to_norm_x", "to_norm_y")
        if any(k not in raw for k in req):
            raise PointerConfinementError(f"Drag action {tool!r} requires all four normalized coordinates {req}.")
        fnx = _parse_unit_norm(raw["from_norm_x"], "from_norm_x")
        fny = _parse_unit_norm(raw["from_norm_y"], "from_norm_y")
        tnx = _parse_unit_norm(raw["to_norm_x"], "to_norm_x")
        tny = _parse_unit_norm(raw["to_norm_y"], "to_norm_y")
        fx_pt, fy_pt, fx_px, fy_px = _to_point_and_pixel(fnx, fny)
        tx_pt, ty_pt, tx_px, ty_px = _to_point_and_pixel(tnx, tny)
        mapped.update(
            {
                "from_norm_x": fnx,
                "from_norm_y": fny,
                "to_norm_x": tnx,
                "to_norm_y": tny,
                "from_x": fx_pt,
                "from_y": fy_pt,
                "to_x": tx_pt,
                "to_y": ty_pt,
                "from_pixel_x": fx_px,
                "from_pixel_y": fy_px,
                "to_pixel_x": tx_px,
                "to_pixel_y": ty_px,
            }
        )
    elif tool in _SCROLL_TOOLS:
        has_x = "norm_x" in raw
        has_y = "norm_y" in raw
        if has_x != has_y:
            raise PointerConfinementError("Scroll action received partial coordinates; supply both norm_x and norm_y or neither.")
        nx = _parse_unit_norm(raw["norm_x"], "norm_x") if has_x else 0.5
        ny = _parse_unit_norm(raw["norm_y"], "norm_y") if has_y else 0.5
        x_pt, y_pt, x_px, y_px = _to_point_and_pixel(nx, ny)
        mapped["norm_x"] = nx
        mapped["norm_y"] = ny
        mapped["x"] = x_pt
        mapped["y"] = y_pt
        mapped["pixel_x"] = x_px
        mapped["pixel_y"] = y_px

    mapped["display_id"] = display.display_id
    mapped["display_bounds"] = {"x": bx, "y": by, "width": bw, "height": bh}
    mapped["scale_factor"] = scale
    mapped["coordinate_space"] = "desktop_points"
    return mapped


def compute_union_bounds(displays: Sequence[LiveDisplayOption]) -> Optional[dict[str, int]]:
    """Compute exact desktop-point union geometry across all opted-in displays (including negative origins)."""
    if not displays:
        return None
    min_x = min(int(d.x) for d in displays)
    min_y = min(int(d.y) for d in displays)
    max_x = max(int(d.x) + int(d.width) for d in displays)
    max_y = max(int(d.y) + int(d.height) for d in displays)
    if max_x <= min_x or max_y <= min_y:
        return None
    return {"x": min_x, "y": min_y, "width": max_x - min_x, "height": max_y - min_y}


def map_action_to_opted_in_displays(
    tool_name: str,
    args: Mapping[str, Any],
    displays: Sequence[LiveDisplayOption],
    *,
    active_display_id: Optional[str] = None,
    screenshot_sizes: Optional[Mapping[str, tuple[int, int]]] = None,
) -> dict[str, Any]:
    """Resolve and strictly confine a pointer action to an explicitly opted-in display.

    - If ``display_id`` is provided in ``args``, it MUST belong to ``displays`` (rejects unshared or hotplugged displays).
    - If ``len(displays) == 1`` and ``display_id`` is omitted, targets that display.
    - If ``len(displays) > 1`` and ``display_id`` is omitted, uses ``active_display_id`` if set and opted-in.
    - Otherwise (multiple shared displays, no ``display_id``, no active display) the coordinates are read
      as fractions of the composited all-displays frame that Live streams to the model (the union of the
      shared displays in their real arrangement) and resolved to whichever shared display contains that
      point. An omitted ``display_id`` is never rejected as ambiguous.
    """
    tool = (tool_name or "").strip().lower()
    raw = dict(args or {})
    if tool not in _POINTER_TOOLS:
        if active_display_id:
            raw.setdefault("display_id", str(active_display_id))
        elif len(displays) == 1:
            raw.setdefault("display_id", displays[0].display_id)
        return raw

    if not displays:
        raise PointerConfinementError("No displays are shared; refusing pointer action.")

    by_id = {str(d.display_id): d for d in displays}
    requested_id = raw.get("display_id")
    if requested_id is not None and str(requested_id).strip():
        req_key = str(requested_id).strip()
        if req_key not in by_id:
            raise PointerConfinementError(
                f"Target display {req_key!r} is not in the opted-in displays {sorted(by_id.keys())}; refusing pointer action."
            )
        target = by_id[req_key]
    elif len(displays) == 1:
        target = displays[0]
    elif active_display_id is not None and str(active_display_id) in by_id:
        target = by_id[str(active_display_id)]
    else:
        return _map_composite_action_to_displays(tool, raw, displays)

    shot_size = (screenshot_sizes or {}).get(target.display_id)
    return map_action_to_pinned_display(tool, raw, target, screenshot_size=shot_size)


def _composite_point_to_desktop(nx: float, ny: float, union: Mapping[str, int]) -> tuple[int, int]:
    """Map normalized coordinates of the composited multi-display frame to desktop points."""
    ux = union["x"] + min(union["width"] - 1, max(0, int(math.floor(nx * union["width"]))))
    uy = union["y"] + min(union["height"] - 1, max(0, int(math.floor(ny * union["height"]))))
    return ux, uy


def _display_containing_point(
    displays: Sequence[LiveDisplayOption], x: int, y: int
) -> Optional[LiveDisplayOption]:
    for d in displays:
        if int(d.x) <= x < int(d.x) + int(d.width) and int(d.y) <= y < int(d.y) + int(d.height):
            return d
    return None


def _local_norm_for_point(display: LiveDisplayOption, x: int, y: int) -> tuple[float, float]:
    """Display-local normalized coords at the centre of desktop point (x, y) on ``display``."""
    lx = (x - int(display.x) + 0.5) / float(int(display.width))
    ly = (y - int(display.y) + 0.5) / float(int(display.height))
    return min(1.0, max(0.0, lx)), min(1.0, max(0.0, ly))


def _map_composite_action_to_displays(
    tool: str,
    raw: Mapping[str, Any],
    displays: Sequence[LiveDisplayOption],
) -> dict[str, Any]:
    """Resolve a pointer action whose normalized coords refer to the composited all-displays frame."""
    union = compute_union_bounds(displays)
    if union is None:
        raise PointerConfinementError("Shared display geometry is invalid; refusing pointer action.")
    args = dict(raw)
    args.pop("display_id", None)

    if tool in _DRAG_TOOLS:
        pairs = (("from_norm_x", "from_norm_y"), ("to_norm_x", "to_norm_y"))
        if any(k not in args for pair in pairs for k in pair):
            raise PointerConfinementError(f"Drag action {tool!r} requires all four normalized coordinates.")
    else:
        pairs = (("norm_x", "norm_y"),)
        if tool in _POINT_REQUIRED_TOOLS and ("norm_x" not in args or "norm_y" not in args):
            raise PointerConfinementError(f"Pointer action {tool!r} requires both norm_x and norm_y.")
        if tool in _SCROLL_TOOLS and (("norm_x" in args) != ("norm_y" in args)):
            raise PointerConfinementError("Scroll action received partial coordinates; supply both norm_x and norm_y or neither.")

    resolved: list[tuple[LiveDisplayOption, int, int]] = []
    for kx, ky in pairs:
        nx = _parse_unit_norm(args[kx], kx) if kx in args else 0.5
        ny = _parse_unit_norm(args[ky], ky) if ky in args else 0.5
        px, py = _composite_point_to_desktop(nx, ny, union)
        disp = _display_containing_point(displays, px, py)
        if disp is None:
            raise PointerConfinementError(
                f"Pointer target ({px}, {py}) falls in a gap between the shared displays; refusing pointer action."
            )
        resolved.append((disp, px, py))
        lx, ly = _local_norm_for_point(disp, px, py)
        args[kx], args[ky] = lx, ly

    target = resolved[0][0]
    mapped = map_action_to_pinned_display(tool, args, target)
    # Pin the exact desktop points derived from the composite frame.
    if tool in _DRAG_TOOLS:
        (fd, fx, fy), (td, tx, ty) = resolved
        mapped.update({"from_x": fx, "from_y": fy, "to_x": tx, "to_y": ty})
        if str(td.display_id) != str(fd.display_id):
            # Cross-display drag: confine against the union instead of one display.
            mapped["display_bounds"] = dict(union)
    else:
        mapped["x"], mapped["y"] = resolved[0][1], resolved[0][2]
    mapped["coordinate_frame"] = "shared_displays_composite"
    return mapped

