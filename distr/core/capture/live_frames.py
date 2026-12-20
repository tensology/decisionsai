"""Prepare sidecar screenshots before forwarding them to a live model."""

from __future__ import annotations

import base64
from io import BytesIO
from time import monotonic
from typing import Any, Mapping

from PIL import Image

from .change_gate import ChangeGate, downscale_image
from .secure_field_mask import extract_secure_field_rects, mask_secure_fields


class DisplayUnavailableError(RuntimeError):
    """Raised when an explicitly pinned display disappears or does not match."""


def _active_display_ids(entries) -> set[str]:
    ids: set[str] = set()
    for item in entries or ():
        if isinstance(item, Mapping):
            did = item.get("display_id", item.get("id"))
            if did is not None:
                ids.add(str(did))
        elif item is not None:
            ids.add(str(item))
    return ids


def capture_live_screen(
    resolve_rects,
    *,
    caller=None,
    display_id: int | str | None = None,
    list_active_displays=None,
):
    """Resolve sensitive areas for this capture, returning no frame if unavailable.

    When ``display_id`` is provided, the display is strictly pinned: if it is
    absent from ``list_active_displays`` or the capture reports a different
    display, ``DisplayUnavailableError`` is raised instead of falling back.
    The resolver must map its coordinates to the captured display's pixel space.
    """
    if display_id is not None and list_active_displays is not None:
        if str(display_id) not in _active_display_ids(list_active_displays()):
            raise DisplayUnavailableError(f"Pinned display {display_id!r} is no longer connected.")
    if caller is None:
        from distr.core.agent.tools.input.sidecar_http import call_sidecar_tool
        caller = call_sidecar_tool
    params: dict[str, Any] = {"display_id": display_id} if display_id is not None else {}
    result = caller("capture_screen", params, timeout=5)
    if isinstance(result, Mapping) and result.get("display_missing"):
        raise DisplayUnavailableError(f"Pinned display {display_id!r} is no longer connected.")
    if display_id is not None and isinstance(result, Mapping):
        returned_id = result.get("display_id")
        if returned_id is not None and str(returned_id) != str(display_id):
            raise DisplayUnavailableError(
                f"Pinned display {display_id!r} mismatch (got {returned_id!r}); refusing silent fallback."
            )
    if not result or not result.get("data"):
        return {}
    rects = resolve_rects(result)
    return {**result, "secure_rects": rects} if rects is not None else {}


class LiveFrames:
    """One gate per session. Redaction coordinates are in source image pixels."""

    def __init__(self):
        self.gate = ChangeGate()

    def prepare(self, result: Mapping[str, Any]) -> Image.Image | None:
        data = result.get("data") or result.get("image") or result.get("image_base64")
        if not data:
            return None
        supplied = result.get("secure_rects", [])
        if not isinstance(supplied, (list, tuple)):
            return None
        rects = list(supplied)
        rects.extend(extract_secure_field_rects(result.get("elements")))
        with Image.open(BytesIO(base64.b64decode(data, validate=True))) as raw:
            for rect in rects:
                if not isinstance(rect, (tuple, list)) or len(rect) != 4:
                    return None
                x, y, w, h = map(int, rect)
                if w <= 0 or h <= 0 or x >= raw.width or y >= raw.height or x + w <= 0 or y + h <= 0:
                    return None
            image = mask_secure_fields(raw, rects)
        keep, _, _ = self.gate.check(image, monotonic())
        return downscale_image(image, 1280) if keep else None
