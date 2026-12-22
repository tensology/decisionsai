"""Change-gated thumbnail frame filter + busy-screen animated-region suppression.

Adapted from Freefall's `capture/gate.py` and `BENCHMARKS.md` Step 9 (MIT):
- `ChangeGate` compares `96x60` grayscale thumbnails (`diff_score >= 1.5`) with a
  `heartbeat_s` (2.0 s) floor so static screens burn zero redundant frames.
- `BusyScreenFilter` tracks the bounding box `(x0, y0, x1, y1)` of changing pixels
  on `96x60` thumbnails. When a video, animated ad banner, or spinner keeps
  mutating the *same* region while the Accessibility `ElementTable.content_hash`
  has not changed, `should_send_to_model()` suppresses the frame (-30 to -40%
  wasted vision tokens on busy screens), while immediately forwarding any frame
  where a *new* screen area changes or the AX table mutates.
"""

from __future__ import annotations

import io

from PIL import Image, ImageChops, ImageStat

THUMB_SIZE = (96, 60)
PIXEL_DIFF_CUTOFF = 14


def fit_size(width: int, height: int, max_edge: int) -> tuple[int, int]:
    long_edge = max(width, height)
    if long_edge <= max_edge:
        return width, height
    scale = max_edge / long_edge
    return max(1, round(width * scale)), max(1, round(height * scale))


def downscale_image(img: Image.Image, max_edge: int) -> Image.Image:
    size = fit_size(img.width, img.height, max_edge)
    if size == img.size:
        return img
    return img.resize(size, Image.Resampling.BILINEAR)


def encode_jpeg(img: Image.Image, quality: int = 75) -> bytes:
    if img.mode != "RGB":
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality, optimize=False)
    return buf.getvalue()


def make_thumbnail(img: Image.Image) -> Image.Image:
    return img.convert("L").resize(THUMB_SIZE, Image.Resampling.BILINEAR)


def diff_score(a: Image.Image | None, b: Image.Image) -> float:
    if a is None:
        return 255.0
    from distr.core.native_bridge import get_native

    native = get_native()
    if native is not None and a.mode == "L" and b.mode == "L" and a.size == b.size:
        return float(native.gray_diff_mean(a.tobytes(), b.tobytes()))
    return float(ImageStat.Stat(ImageChops.difference(a, b)).mean[0])


def _box_contains(outer: tuple[int, int, int, int], inner: tuple[int, int, int, int], pad: int = 2) -> bool:
    return (
        inner[0] >= outer[0] - pad
        and inner[1] >= outer[1] - pad
        and inner[2] <= outer[2] + pad
        and inner[3] <= outer[3] + pad
    )


class ChangeGate:
    """Keep a frame only when it visually differs from the last kept frame or heartbeat expires."""

    def __init__(self, threshold: float = 1.5, heartbeat_s: float = 2.0) -> None:
        self.threshold = threshold
        self.heartbeat_s = heartbeat_s
        self.last_thumb: Image.Image | None = None
        self.last_kept_t: float | None = None

    def check(self, img: Image.Image, now_t: float) -> tuple[bool, bool, float]:
        thumb = make_thumbnail(img)
        score = diff_score(self.last_thumb, thumb)
        changed = score >= self.threshold
        heartbeat = self.last_kept_t is None or (now_t - self.last_kept_t) >= self.heartbeat_s
        keep = changed or heartbeat
        if keep:
            self.last_thumb = thumb
            self.last_kept_t = now_t
        return keep, changed, score


class BusyScreenFilter:
    """Suppresses redundant model frames caused by continuous animations inside an unchanged AX state."""

    def __init__(self, min_area_fraction: float = 0.005) -> None:
        self.min_area_fraction = min_area_fraction
        self._prev_thumb: Image.Image | None = None
        self._active_anim_box: tuple[int, int, int, int] | None = None
        self._last_ax_hash: str | None = None
        self.suppressed_frames: int = 0
        self.forwarded_frames: int = 0

    def should_send_to_model(self, img: Image.Image, *, ax_hash: str = "") -> bool:
        thumb = make_thumbnail(img)
        if self._prev_thumb is None:
            self._prev_thumb = thumb
            self._last_ax_hash = ax_hash
            self.forwarded_frames += 1
            return True

        from distr.core.native_bridge import get_native

        native = get_native()
        if native is not None and self._prev_thumb.mode == "L" and thumb.mode == "L":
            bbox = native.gray_diff_bbox(
                self._prev_thumb.tobytes(),
                thumb.tobytes(),
                THUMB_SIZE[0],
                THUMB_SIZE[1],
                PIXEL_DIFF_CUTOFF,
            )
            self._prev_thumb = thumb
        else:
            diff = ImageChops.difference(self._prev_thumb, thumb)
            self._prev_thumb = thumb
            mask = diff.point(lambda v: 255 if v >= PIXEL_DIFF_CUTOFF else 0)
            bbox = mask.getbbox()
        ax_changed = bool(ax_hash and self._last_ax_hash and ax_hash != self._last_ax_hash)
        if ax_hash:
            self._last_ax_hash = ax_hash

        if bbox is None:
            if ax_changed:
                self.forwarded_frames += 1
                return True
            self.suppressed_frames += 1
            return False

        area_frac = ((bbox[2] - bbox[0]) * (bbox[3] - bbox[1])) / float(THUMB_SIZE[0] * THUMB_SIZE[1])
        if area_frac < self.min_area_fraction and not ax_changed:
            # Tiny cursor blink without AX change
            self.suppressed_frames += 1
            return False

        if not ax_changed and self._active_anim_box is not None and _box_contains(self._active_anim_box, bbox):
            # Change stayed inside an already-animating region with unchanged AX tree -> suppress!
            self.suppressed_frames += 1
            return False

        # New area changed (or AX tree changed): record region and forward frame
        self._active_anim_box = bbox
        self.forwarded_frames += 1
        return True
