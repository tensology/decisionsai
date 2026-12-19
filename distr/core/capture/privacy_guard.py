"""App-scoped Private Capture window masking and fail-closed `FrameGuard` pixel-leak detector.

Adapted from Freefall's `privacy.py` (MIT):
- `mask_frame_to_rects()` blacks out every pixel outside the target application's
  window rectangles `[x, y, w, h]` so background apps (Mail, WhatsApp, terminals,
  password managers) never leave the machine.
- `FrameGuard` verifies every outgoing JPEG fail-closed: if more than `limit`
  (`0.5%`, accounting for JPEG edge bleed within `pad=6` px) of pixels outside
  the target window rects are lit (`gray > 24`), or if no rects are known for
  longer than `max_held_s`, the guard trips and blocks every subsequent frame.
"""

from __future__ import annotations

from io import BytesIO
import time
from typing import Sequence

from PIL import Image, ImageChops, ImageDraw

from .secure_field_mask import (
    extract_secure_field_rects,
    is_secure_field_element,
    mask_secure_fields,
    verify_secure_fields_masked,
)

LIT_THRESHOLD = 24
DEFAULT_LEAK_LIMIT = 0.005


def _clean_rects(rects: Sequence[Sequence[int | float]] | None) -> list[list[int]]:
    if not rects:
        return []
    out: list[list[int]] = []
    for r in rects:
        if isinstance(r, (list, tuple)) and len(r) == 4:
            x, y, w, h = int(r[0]), int(r[1]), int(r[2]), int(r[3])
            if w > 0 and h > 0:
                out.append([x, y, w, h])
    return out


def mask_frame_to_rects(
    img: Image.Image,
    rects: Sequence[Sequence[int | float]],
) -> Image.Image:
    """Return a copy of `img` with everything outside `rects` (`[x, y, w, h]`) blacked out."""
    valid = _clean_rects(rects)
    rgb = img.convert("RGB")
    black = Image.new("RGB", rgb.size, (0, 0, 0))
    if not valid:
        return black
    alpha_mask = Image.new("L", rgb.size, 0)
    draw = ImageDraw.Draw(alpha_mask)
    for x, y, w, h in valid:
        x0 = max(0, x)
        y0 = max(0, y)
        x1 = min(rgb.width, x + w)
        y1 = min(rgb.height, y + h)
        if x1 > x0 and y1 > y0:
            draw.rectangle((x0, y0, x1 - 1, y1 - 1), fill=255)
    return Image.composite(rgb, black, alpha_mask)


def _lit_outside_gray(gray: Image.Image, rects: list[list[int]], pad: int = 6) -> float:
    keep = Image.new("L", gray.size, 255)
    draw = ImageDraw.Draw(keep)
    for x, y, w, h in rects:
        draw.rectangle((x - pad, y - pad, x + w + pad, y + h + pad), fill=0)
    outside_pixels = keep.histogram()[255]
    if outside_pixels <= 0:
        return 0.0
    lit = gray.point(lambda v: 255 if v > LIT_THRESHOLD else 0)
    leaked = ImageChops.multiply(lit, keep).histogram()[255]
    return leaked / float(outside_pixels)


def lit_outside_rects(jpeg_bytes: bytes, rects: Sequence[Sequence[int | float]], pad: int = 6) -> float:
    """Fraction (`0.0..1.0`) of lit pixels outside `rects` in `jpeg_bytes`."""
    valid = _clean_rects(rects)
    if not valid:
        return 1.0
    with Image.open(BytesIO(jpeg_bytes)) as im:
        return _lit_outside_gray(im.convert("L"), valid, pad=pad)


class FrameGuard:
    """Fail-closed per-frame privacy verifier for App-Scoped Private Mode."""

    def __init__(
        self,
        rects: Sequence[Sequence[int | float]] | None = None,
        size: tuple[int, int] | None = None,
        *,
        limit: float = DEFAULT_LEAK_LIMIT,
        max_held_s: float = 2.0,
    ) -> None:
        self.by_size: dict[tuple[int, int], list[list[int]]] = {}
        self.any_size: list[list[int]] = _clean_rects(rects) if size is None else []
        if size is not None and rects is not None:
            self.learn(size, rects)
        self.limit = limit
        self.max_held_s = max_held_s
        self.passed = 0
        self.blocked = 0
        self.held = 0
        self.held_since: float | None = None
        self.tripped: str | None = None
        self.worst = 0.0

    def learn(self, size: tuple[int, int], rects: Sequence[Sequence[int | float]]) -> None:
        cleaned = _clean_rects(rects)
        if cleaned and len(size) == 2:
            self.by_size[(int(size[0]), int(size[1]))] = cleaned

    def check_jpeg(self, jpeg_bytes: bytes) -> bool:
        if self.tripped:
            self.blocked += 1
            return False
        with Image.open(BytesIO(jpeg_bytes)) as im:
            size = im.size
            rects = self.by_size.get(size) or self.any_size
            frac = _lit_outside_gray(im.convert("L"), rects) if rects else 1.0

        now = time.monotonic()
        if not rects:
            self.held += 1
            if self.held_since is None:
                self.held_since = now
            elif (now - self.held_since) > self.max_held_s:
                self.tripped = f"frames held without target window rects for >{self.max_held_s:g}s"
            return False

        self.held_since = None
        self.worst = max(self.worst, frac)
        if frac <= self.limit:
            self.passed += 1
            return True

        self.blocked += 1
        self.tripped = f"{size[0]}x{size[1]} frame leaked {frac:.2%} lit pixels outside target app windows"
        return False
