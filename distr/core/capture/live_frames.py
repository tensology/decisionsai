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
    if not result or (not result.get("data") and not result.get("shm_frame")):
        return {}
    rects = resolve_rects(result)
    return (
        {**result, "secure_rects": rects, "secure_rects_post_attached": True}
        if rects is not None
        else {}
    )


def _validate_secure_rects_bounds(rects: list[Any], width: int, height: int) -> bool:
    for rect in rects:
        if not isinstance(rect, (tuple, list)) or len(rect) != 4:
            return False
        x, y, w, h = map(int, rect)
        if w <= 0 or h <= 0 or x >= width or y >= height or x + w <= 0 or y + h <= 0:
            return False
    return True


class LiveFrames:
    """One gate per session. Redaction coordinates are in source image pixels."""

    def __init__(self):
        self.gate = ChangeGate()

    def prepare(self, result: Mapping[str, Any], *, force: bool = False) -> Image.Image | None:
        supplied = result.get("secure_rects", [])
        if not isinstance(supplied, (list, tuple)):
            return None
        extra_elem_rects = extract_secure_field_rects(result.get("elements"))
        rects = list(supplied) + extra_elem_rects

        # Fast path (Phase 3 / WS-5): zero-copy POSIX mmap RGBA frame ring without PNG decode.
        raw_shm_img: Image.Image | None = None
        shm_meta = result.get("shm_frame")
        if isinstance(shm_meta, Mapping):
            from distr.core.agent.tools.input.sidecar_http import read_shm_frame_as_pil

            raw_shm_img = read_shm_frame_as_pil(shm_meta)

        if raw_shm_img is not None:
            if not _validate_secure_rects_bounds(rects, raw_shm_img.width, raw_shm_img.height):
                return None
            already_masked = (
                result.get("secure_masked_native") is True
                and not result.get("secure_rects_post_attached")
                and not extra_elem_rects
                and int(result.get("secure_fields_masked") or 0) >= len(rects)
            )
            if not rects or already_masked:
                image = raw_shm_img.convert("RGB")
            else:
                image = mask_secure_fields(raw_shm_img, rects)
        else:
            data = result.get("data") or result.get("image") or result.get("image_base64")
            if not data:
                return None
            with Image.open(BytesIO(base64.b64decode(data, validate=True))) as raw:
                if not _validate_secure_rects_bounds(rects, raw.width, raw.height):
                    return None
                already_masked = (
                    result.get("secure_masked_native") is True
                    and not result.get("secure_rects_post_attached")
                    and not extra_elem_rects
                    and int(result.get("secure_fields_masked") or 0) >= len(rects)
                )
                if not rects or already_masked:
                    image = raw.convert("RGB")
                else:
                    image = mask_secure_fields(raw, rects)

        keep, _, _ = self.gate.check(image, monotonic())
        if force:
            keep = True
        cap = 1920 if (image.width / max(1, image.height)) > 2.5 else 1280
        return downscale_image(image, cap) if keep else None
