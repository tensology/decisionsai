"""Change-gated screen capture, busy-screen animated-region suppression, and window-masked privacy guard."""

from __future__ import annotations

from .change_gate import BusyScreenFilter, ChangeGate, diff_score, downscale_image, encode_jpeg
from .privacy_guard import FrameGuard, lit_outside_rects, mask_frame_to_rects

__all__ = [
    "BusyScreenFilter",
    "ChangeGate",
    "FrameGuard",
    "diff_score",
    "downscale_image",
    "encode_jpeg",
    "lit_outside_rects",
    "mask_frame_to_rects",
]
