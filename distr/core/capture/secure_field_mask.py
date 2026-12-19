"""Pixel-level secure-field (password / OTP / CVV) redaction before frame encoding.

Inspired by Freefall 0.3.0's ``SecureFieldMask.swift`` (MIT):
Blacks out every ``AXSecureTextField`` and password/credential/OTP input rect
directly on raw PIL frames before JPEG/WebP compression so secrets never leave
the machine, even inside a non-private browser window.
"""

from __future__ import annotations

from io import BytesIO
import re
from typing import Any, Mapping, Sequence

from PIL import Image, ImageDraw

from distr.core.decide.local import normalize_visible_text

SECURE_FIELD_ROLES: frozenset[str] = frozenset(
    {
        "axsecuretextfield",
        "securetextfield",
        "password",
        "passwordfield",
        "password field",
    }
)

SECURE_LABEL_RE = re.compile(
    r"\b(password|passcode|passphrase|pin|otp|2fa|totp|cvv|cvc|security\s*code|"
    r"secret\s*key|api\s*key|private\s*key|recovery\s*phrase|seed\s*phrase|"
    r"mot\s+de\s+passe|contrase[nñ]a|passwort|كلمة\s+المرور)\b",
    re.I,
)


def is_secure_field_element(el: Mapping[str, Any]) -> bool:
    """Return True if an AX element represents a password or secret input."""
    role = normalize_visible_text(str(el.get("role") or el.get("control_type") or ""))
    if role in SECURE_FIELD_ROLES or "secure" in role or "password" in role:
        return True
    for key in ("title", "label", "name", "placeholder", "id", "help"):
        val = el.get(key)
        if isinstance(val, str) and val.strip() and SECURE_LABEL_RE.search(val):
            return True
    return False


def extract_secure_field_rects(
    elements: Sequence[Mapping[str, Any]] | None,
    *,
    pad: int = 6,
) -> list[list[int]]:
    """Return padded ``[x, y, w, h]`` rectangles for every secure field in ``elements``."""
    if not elements:
        return []
    out: list[list[int]] = []
    p = max(0, int(pad))
    for el in elements:
        if not isinstance(el, Mapping) or not is_secure_field_element(el):
            continue
        rect = el.get("rect") if isinstance(el.get("rect"), Mapping) else el
        try:
            x = int(rect.get("x", 0))
            y = int(rect.get("y", 0))
            w = int(rect.get("w", 0))
            h = int(rect.get("h", 0))
        except (TypeError, ValueError):
            continue
        if w <= 0 or h <= 0:
            continue
        out.append([max(0, x - p), max(0, y - p), w + 2 * p, h + 2 * p])
    return out


def mask_secure_fields(
    img: Image.Image,
    secure_rects: Sequence[Sequence[int | float]] | None,
) -> Image.Image:
    """Return a copy of ``img`` with every ``secure_rects`` box filled solid black."""
    rgb = img.convert("RGB").copy()
    if not secure_rects:
        return rgb
    draw = ImageDraw.Draw(rgb)
    for r in secure_rects:
        if not isinstance(r, (list, tuple)) or len(r) != 4:
            continue
        x, y, w, h = int(r[0]), int(r[1]), int(r[2]), int(r[3])
        if w <= 0 or h <= 0:
            continue
        x0 = max(0, x)
        y0 = max(0, y)
        x1 = min(rgb.width, x + w)
        y1 = min(rgb.height, y + h)
        if x1 > x0 and y1 > y0:
            draw.rectangle((x0, y0, x1 - 1, y1 - 1), fill=(0, 0, 0))
    return rgb


def verify_secure_fields_masked(
    jpeg_bytes: bytes,
    secure_rects: Sequence[Sequence[int | float]] | None,
    *,
    lit_threshold: int = 24,
    max_lit_fraction: float = 0.01,
) -> bool:
    """Fail-closed check confirming all ``secure_rects`` interiors are dark in ``jpeg_bytes``."""
    if not secure_rects:
        return True
    with Image.open(BytesIO(jpeg_bytes)) as im:
        gray = im.convert("L")
        for r in secure_rects:
            if not isinstance(r, (list, tuple)) or len(r) != 4:
                continue
            x, y, w, h = int(r[0]), int(r[1]), int(r[2]), int(r[3])
            if w <= 4 or h <= 4:
                continue
            # Inset by 2 px to ignore JPEG chroma/ringing at the outer border
            x0 = max(0, x + 2)
            y0 = max(0, y + 2)
            x1 = min(gray.width, x + w - 2)
            y1 = min(gray.height, y + h - 2)
            if x1 <= x0 or y1 <= y0:
                continue
            crop = gray.crop((x0, y0, x1, y1))
            hist = crop.histogram()
            total = sum(hist)
            if total <= 0:
                continue
            lit = sum(hist[lit_threshold + 1 :])
            if (lit / float(total)) > max_lit_fraction:
                return False
    return True
