"""Race-safe close-up zoom grounding for small or dense desktop targets.

Adapted from Opensky's `app/zoom.js` and `app/controls/detail.js` (MIT) and
extended for DecisionsAI Basejump Live:
- Validates normalized `0-1000` crop rectangles (`10 <= w,h <= 500`, inside screen).
- Produces high-quality close-up crops (`quality=92`) with exact pixel rects.
- Translates close-up `0-1000` coordinates back to full-screen `0-1000` and logical
  pixels with inward subpixel clamping so clicks never land outside the inspected crop
  on Retina/HiDPI displays.
- Verifies that the underlying region did not change between the overview frame and the
  close-up capture (`verify_zoom_patch_unchanged`), invalidating stale crops instead of
  clicking blind.
"""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
import base64
from typing import Any, Mapping, Optional

from PIL import Image

try:
    import decisions_native as _decisions_native
except Exception:
    _decisions_native = None

MAX_ZOOMS_PER_REQUEST = 3
_EPSILON = 1e-8


@dataclass(frozen=True)
class ZoomRegion:
    """Normalized 0-1000 full-screen rectangle for close-up inspection."""

    x: int
    y: int
    w: int
    h: int

    def is_valid(self) -> bool:
        return (
            isinstance(self.x, int)
            and isinstance(self.y, int)
            and isinstance(self.w, int)
            and isinstance(self.h, int)
            and not isinstance(self.x, bool)
            and not isinstance(self.y, bool)
            and not isinstance(self.w, bool)
            and not isinstance(self.h, bool)
            and self.x >= 0
            and self.y >= 0
            and 10 <= self.w <= 500
            and 10 <= self.h <= 500
            and self.x + self.w <= 1000
            and self.y + self.h <= 1000
        )

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any]) -> "ZoomRegion":
        try:
            x = int(raw["x"])
            y = int(raw["y"])
            w = int(raw["w"])
            h = int(raw["h"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"Invalid zoom region fields: {exc}") from exc
        region = cls(x=x, y=y, w=w, h=h)
        if not region.is_valid():
            raise ValueError(
                f"Invalid zoom region ({x}, {y}, {w}, {h}): expected 0..1000 inside screen with 10 <= w,h <= 500"
            )
        return region

    def to_dict(self) -> dict[str, int]:
        return {"x": self.x, "y": self.y, "w": self.w, "h": self.h}


@dataclass(frozen=True)
class ZoomCropResult:
    region: ZoomRegion
    pixel_rect: tuple[int, int, int, int]  # (left, top, right, bottom)
    crop_image: Image.Image
    crop_jpeg_b64: str
    crop_width: int
    crop_height: int
    source_width: int
    source_height: int


def compute_pixel_rect(img_w: int, img_h: int, region: ZoomRegion) -> tuple[int, int, int, int]:
    """Convert normalized 0-1000 ZoomRegion into clamped pixel `(left, top, right, bottom)`."""
    if img_w <= 0 or img_h <= 0:
        raise ValueError("Image dimensions must be positive")
    if not region.is_valid():
        raise ValueError("Invalid zoom region")
    left = max(0, min(img_w - 1, int((region.x * img_w) // 1000)))
    top = max(0, min(img_h - 1, int((region.y * img_h) // 1000)))
    right = max(left + 1, min(img_w, int(((region.x + region.w) * img_w + 999) // 1000)))
    bottom = max(top + 1, min(img_h, int(((region.y + region.h) * img_h + 999) // 1000)))
    return left, top, right, bottom


def crop_for_zoom(
    pil_img: Image.Image,
    region: ZoomRegion,
    *,
    quality: int = 92,
    max_edge: int = 1440,
) -> ZoomCropResult:
    """Produce a crisp close-up JPEG crop for the requested normalized region."""
    rgb = pil_img.convert("RGB")
    src_w, src_h = rgb.size
    rect = compute_pixel_rect(src_w, src_h, region)
    cropped = rgb.crop(rect)
    cw, ch = cropped.size
    if max_edge > 0 and max(cw, ch) > max_edge:
        scale = max_edge / float(max(cw, ch))
        cropped = cropped.resize(
            (max(1, round(cw * scale)), max(1, round(ch * scale))),
            Image.Resampling.LANCZOS,
        )
        cw, ch = cropped.size
    buf = BytesIO()
    cropped.save(buf, format="JPEG", quality=int(quality), optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return ZoomCropResult(
        region=region,
        pixel_rect=rect,
        crop_image=cropped,
        crop_jpeg_b64=b64,
        crop_width=cw,
        crop_height=ch,
        source_width=src_w,
        source_height=src_h,
    )


def _point_inside_crop(value: float, start: int, size: int, length: Optional[int]) -> bool:
    """Ensure a mapped full-screen coordinate rounds inside the exclusive crop bounds."""
    if length is None:
        return start - _EPSILON <= value < start + size
    if not isinstance(length, int) or length <= 0:
        return False
    pixel = round((value * length) / 1000.0)
    return (
        pixel >= (start * length) / 1000.0 - _EPSILON
        and pixel < ((start + size) * length) / 1000.0 - _EPSILON
    )


def translate_zoom_point(
    local_x: float,
    local_y: float,
    region: ZoomRegion,
    *,
    display_width: Optional[int] = None,
    display_height: Optional[int] = None,
) -> tuple[float, float]:
    """Translate a 0-1000 point inside `region` back to full-screen 0-1000 coordinates.

    Raises `ValueError` if the translated point falls outside the inspected crop (including
    after Retina/logical pixel rounding).
    """
    if not region.is_valid():
        raise ValueError("Invalid zoom region")
    if not (0.0 <= float(local_x) <= 1000.0 and 0.0 <= float(local_y) <= 1000.0):
        raise ValueError("Local zoom coordinates must be within 0..1000")

    full_x = region.x + (float(local_x) * region.w) / 1000.0
    full_y = region.y + (float(local_y) * region.h) / 1000.0

    # Clamp exact 1000.0 edge slightly inward if needed? Opensky explicitly rejects points
    # that round onto or past the exclusive right/bottom crop boundary so a click never
    # lands on an adjacent control outside the close-up.
    if not _point_inside_crop(full_x, region.x, region.w, display_width) or not _point_inside_crop(
        full_y, region.y, region.h, display_height
    ):
        raise ValueError(
            f"Translated point ({full_x:.2f}, {full_y:.2f}) falls outside zoom crop {region.to_dict()}"
        )
    return full_x, full_y


def verify_zoom_patch_bytes(
    before_rgb: bytes,
    after_rgb: bytes,
    width: int,
    height: int,
    region: ZoomRegion,
    *,
    max_mean_diff: float = 4.0,
) -> tuple[bool, float]:
    """Zero-copy raw RGB24 zoom patch stability check (Rust fast path when available)."""
    if not before_rgb or not after_rgb or width <= 0 or height <= 0:
        return False, 255.0
    left, top, right, bottom = compute_pixel_rect(width, height, region)
    if _decisions_native is not None and hasattr(_decisions_native, "patch_mean_abs_diff_rgb"):
        mean_diff = float(
            _decisions_native.patch_mean_abs_diff_rgb(before_rgb, after_rgb, width, height, left, top, right, bottom)
        )
        return mean_diff <= float(max_mean_diff), round(mean_diff, 3)
    # Pure-Python fallback
    stride = width * 3
    row_bytes = (right - left) * 3
    total = 0
    count = 0
    for y in range(top, bottom):
        start = y * stride + left * 3
        end = start + row_bytes
        sa = before_rgb[start:end]
        sb = after_rgb[start:end]
        total += sum(abs(u - v) for u, v in zip(sa, sb))
        count += len(sa)
    mean_diff = (total / float(count)) if count else 255.0
    return mean_diff <= float(max_mean_diff), round(mean_diff, 3)


def verify_zoom_patch_unchanged(
    before_img: Image.Image,
    after_img: Image.Image,
    region: ZoomRegion,
    *,
    max_mean_diff: float = 4.0,
) -> tuple[bool, float]:
    """Check whether the crop patch remained visually stable between overview and zoom capture.

    Returns `(unchanged, mean_abs_diff)`. Uses Rust `decisions_native.patch_mean_abs_diff_rgb`
    when available, falling back cleanly to PIL.
    """
    if before_img is None or after_img is None:
        return False, 255.0
    b_rgb = before_img.convert("RGB")
    a_rgb = after_img.convert("RGB")
    if a_rgb.size != b_rgb.size:
        a_rgb = a_rgb.resize(b_rgb.size, Image.Resampling.BILINEAR)
    w, h = b_rgb.size
    if _decisions_native is not None and hasattr(_decisions_native, "patch_mean_abs_diff_rgb"):
        return verify_zoom_patch_bytes(
            b_rgb.tobytes(),
            a_rgb.tobytes(),
            w,
            h,
            region,
            max_mean_diff=max_mean_diff,
        )

    rect = compute_pixel_rect(w, h, region)
    b_patch = b_rgb.crop(rect).resize((48, 48), Image.Resampling.BILINEAR)
    a_patch = a_rgb.crop(rect).resize((48, 48), Image.Resampling.BILINEAR)

    b_bytes = b_patch.tobytes()
    a_bytes = a_patch.tobytes()
    if not b_bytes or len(b_bytes) != len(a_bytes):
        return False, 255.0
    total = sum(abs(x - y) for x, y in zip(b_bytes, a_bytes))
    mean_diff = total / float(len(b_bytes))
    return mean_diff <= float(max_mean_diff), round(mean_diff, 3)


class ZoomBudgetTracker:
    """Enforces Opensky's per-request close-up limit (max 3 zoom reads per turn)."""

    def __init__(self, max_zooms: int = MAX_ZOOMS_PER_REQUEST) -> None:
        self.max_zooms = max(1, int(max_zooms))
        self.used: int = 0

    def reset(self) -> None:
        self.used = 0

    def consume(self) -> tuple[bool, str]:
        if self.used >= self.max_zooms:
            return False, f"Zoom limit reached ({self.max_zooms} close-ups per request)."
        self.used += 1
        return True, ""
