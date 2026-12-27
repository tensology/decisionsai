"""3-Tier Self-Healing Target Resolution for Semantic Actions.

Resolution cascade for any pointer step (click / double_click / scroll):
  Tier 1 (<20ms, $0): Live Accessibility (AX) element match by role/title/label/id.
  Tier 2 (<80ms, $0): Local ANE OCR match for target text, or calibrated window-relative
                      projection onto the target app's current window bounds.
  Tier 3 (Self-Heal): Vision/Basejump escalation for the single drifted step, patching
                      the healed selector back onto disk so future runs stay at Tier 1.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import logging
from pathlib import Path
from typing import Any, Callable, Optional

from distr.core.actions.compiler import SemanticStep

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ResolvedTarget:
    x: int
    y: int
    tier: str  # "tier1_ax" | "tier2_ocr" | "tier2_window_rel" | "tier3_healed" | "fallback_abs"
    healed: bool = False
    healed_context: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _default_window_bounds_lookup(app_name: str) -> dict[str, float] | None:
    """Best-effort lookup of the frontmost window bounds for *app_name* on macOS."""
    if not app_name:
        return None
    try:
        from AppKit import NSWorkspace
        from ApplicationServices import (
            AXUIElementCopyAttributeValue,
            AXUIElementCreateApplication,
            AXValueGetValue,
            kAXValueCGPointType,
            kAXValueCGSizeType,
        )
        ws = NSWorkspace.sharedWorkspace()
        for app in ws.runningApplications():
            if str(app.localizedName() or "").lower() == app_name.lower():
                app_el = AXUIElementCreateApplication(int(app.processIdentifier()))
                err, win = AXUIElementCopyAttributeValue(app_el, "AXFocusedWindow", None)
                if err != 0 or win is None:
                    err, wins = AXUIElementCopyAttributeValue(app_el, "AXWindows", None)
                    win = wins[0] if (err == 0 and wins) else None
                if win is None:
                    return None
                e1, pos_v = AXUIElementCopyAttributeValue(win, "AXPosition", None)
                e2, sz_v = AXUIElementCopyAttributeValue(win, "AXSize", None)
                if e1 == 0 and e2 == 0 and pos_v is not None and sz_v is not None:
                    ok_p, pt = AXValueGetValue(pos_v, kAXValueCGPointType, None)
                    ok_s, sz = AXValueGetValue(sz_v, kAXValueCGSizeType, None)
                    if ok_p and ok_s and sz.width > 0 and sz.height > 0:
                        return {
                            "x": float(pt.x),
                            "y": float(pt.y),
                            "w": float(sz.width),
                            "h": float(sz.height),
                        }
    except Exception:
        pass
    return None


def resolve_step_target(
    step: SemanticStep,
    *,
    ax_resolver: Optional[Callable[[dict[str, Any]], tuple[int, int] | None]] = None,
    ocr_resolver: Optional[Callable[[str, dict[str, Any]], tuple[int, int] | None]] = None,
    window_bounds_lookup: Optional[Callable[[str], dict[str, float] | None]] = None,
    vision_healer: Optional[Callable[[SemanticStep], dict[str, Any] | None]] = None,
    patch_file: Optional[Path] = None,
) -> Optional[ResolvedTarget]:
    """Resolve the live screen coordinates for a pointer SemanticStep via the 3-tier cascade."""
    ctx = step.context or {}
    params = step.params or {}
    app_name = str(ctx.get("app") or "").strip()
    label = str(ctx.get("ax_title") or ctx.get("ax_label") or ctx.get("ax_identifier") or "").strip()

    # Tier 1: Native AX element lookup
    if ax_resolver is not None and (label or ctx.get("ax_role")):
        try:
            hit = ax_resolver(ctx)
            if hit is not None:
                return ResolvedTarget(x=int(hit[0]), y=int(hit[1]), tier="tier1_ax")
        except Exception as exc:
            logger.debug("Tier 1 AX resolver failed for step %s: %s", step.index, exc)

    # Tier 2a: Local ANE OCR match for semantic label
    if ocr_resolver is not None and label:
        try:
            hit = ocr_resolver(label, ctx)
            if hit is not None:
                return ResolvedTarget(x=int(hit[0]), y=int(hit[1]), tier="tier2_ocr")
        except Exception as exc:
            logger.debug("Tier 2 OCR resolver failed for step %s: %s", step.index, exc)

    # Tier 2b: Window-relative calibrated projection
    rel_x = ctx.get("rel_x")
    rel_y = ctx.get("rel_y")
    if app_name and rel_x is not None and rel_y is not None:
        bounds_fn = window_bounds_lookup or _default_window_bounds_lookup
        try:
            bounds = bounds_fn(app_name)
            if bounds and bounds.get("w", 0) > 0 and bounds.get("h", 0) > 0:
                px = int(round(bounds["x"] + float(rel_x) * bounds["w"]))
                py = int(round(bounds["y"] + float(rel_y) * bounds["h"]))
                return ResolvedTarget(x=px, y=py, tier="tier2_window_rel")
        except Exception as exc:
            logger.debug("Tier 2 window-relative projection failed for step %s: %s", step.index, exc)

    # Tier 3: Vision / Basejump self-healing + patch-back
    if vision_healer is not None:
        try:
            healed = vision_healer(step)
            if isinstance(healed, dict) and "x" in healed and "y" in healed:
                healed_ctx = dict(ctx)
                for k in ("ax_role", "ax_title", "ax_label", "ax_identifier", "rel_x", "rel_y"):
                    if k in healed and healed[k] is not None:
                        healed_ctx[k] = healed[k]
                resolved = ResolvedTarget(
                    x=int(healed["x"]),
                    y=int(healed["y"]),
                    tier="tier3_healed",
                    healed=True,
                    healed_context=healed_ctx,
                )
                if patch_file is not None:
                    patch_healed_selector(patch_file, step.index, resolved)
                return resolved
        except Exception as exc:
            logger.warning("Tier 3 vision healer failed for step %s: %s", step.index, exc)

    # Final fallback: stored absolute coordinates
    if "x" in params and "y" in params:
        return ResolvedTarget(x=int(params["x"]), y=int(params["y"]), tier="fallback_abs")
    return None


def patch_healed_selector(steps_sidecar_path: Path, step_index: int, resolved: ResolvedTarget) -> bool:
    """Persist a Tier-3 healed selector/coordinate patch into the action's .steps.json sidecar."""
    try:
        if not steps_sidecar_path.exists():
            return False
        data = json.loads(steps_sidecar_path.read_text(encoding="utf-8"))
        steps_list = data.get("steps") if isinstance(data, dict) else None
        if not isinstance(steps_list, list):
            return False
        patched = False
        for item in steps_list:
            if isinstance(item, dict) and int(item.get("index") or -1) == int(step_index):
                item.setdefault("params", {})
                item["params"]["x"] = resolved.x
                item["params"]["y"] = resolved.y
                if resolved.healed_context:
                    item["context"] = dict(resolved.healed_context)
                patched = True
                break
        if patched:
            steps_sidecar_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        return patched
    except Exception as exc:
        logger.warning("Failed to patch healed selector in %s: %s", steps_sidecar_path, exc)
        return False
