"""Numbered, layer-ordered Accessibility element tables (`#N`) with `stale_target` verification.

Adapted from Freefall's `elements.py` (MIT):
- Drops Unicode `Cf` invisible format characters without inserting spaces so
  `"Se\\u200bnd"` reads as `"Send"` to both the planner and the safety gate.
- Strips `value` from `AXSecureTextField` / password elements so credentials
  never enter prompts or logs.
- Orders open top-layer containers (`menu`, `popover`, `sheet`, `dialog`) first
  and annotates them `(in open dialog)` so models click active popovers/modals
  instead of occluded background controls with the same label.
- Drops elements whose center falls outside the captured frame dimensions.
- Supports `verify_not_stale()` right before acting so shifted UI elements fail
  safely with `stale_target` instead of clicking the wrong control.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import time
from typing import Any, Iterator, Mapping
import unicodedata

from distr.core.decide.local import normalize_visible_text
from distr.core.instant_commands import quote_arg

MAX_ELEMENTS = 150
MAX_WIRE_ELEMENTS = 400
MAX_TEXT = 200
PROMPT_VALUE_CHARS = 60
LAYERS: tuple[str, ...] = ("menu", "popover", "sheet", "dialog")
LAYER_PRIORITY: dict[str, int] = {"menu": 0, "popover": 1, "sheet": 2, "dialog": 3}
TEXT_KEYS: tuple[str, ...] = (
    "title",
    "label",
    "name",
    "placeholder",
    "id",
    "value",
    "help",
    "ancestor",
    "dialog",
)
PASSWORD_ROLES: frozenset[str] = frozenset(
    {"axsecuretextfield", "securetextfield", "password", "passwordfield", "password field"}
)


class StaleTargetError(RuntimeError):
    """Raised when an `#N` element's role, label, or bounding box changed before execution."""


def _printable_chars(text: str) -> Iterator[str]:
    for ch in text:
        if ch.isprintable():
            yield ch
        elif unicodedata.category(ch) != "Cf":
            yield " "


def clean_ax_text(value: Any) -> str | None:
    """Collapse whitespace and drop Unicode `Cf` format marks (`Se\\u200bnd` -> `Send`)."""
    if not isinstance(value, str):
        return None
    if not value.isprintable() or any(unicodedata.category(ch) == "Cf" for ch in value):
        value = "".join(_printable_chars(value))
    cleaned = " ".join(value.split())[:MAX_TEXT]
    return cleaned or None


def _friendly_role(raw_role: str) -> str:
    r = (raw_role or "").strip()
    if r.upper().startswith("AX") and len(r) > 2:
        r = r[2:]
    return r.lower() or "element"


def _primary_name(el: Mapping[str, Any]) -> str:
    for k in ("title", "label", "name", "placeholder", "help", "id"):
        v = el.get(k)
        if isinstance(v, str) and v:
            return v
    return ""


def _is_secure_role_or_label(role: str, el: Mapping[str, Any]) -> bool:
    norm_role = normalize_visible_text(role)
    if norm_role in PASSWORD_ROLES or "secure" in norm_role or "password" in norm_role:
        return True
    for k in ("title", "label", "name", "placeholder"):
        v = normalize_visible_text(str(el.get(k) or ""))
        if any(w in v for w in ("password", "passcode", "passphrase")):
            return True
    return False


@dataclass
class ElementTable:
    table_id: str
    frame_seq: int
    width: int
    height: int
    elements: dict[int, dict[str, Any]]
    truncated: bool = False
    captured_t: float = field(default_factory=time.monotonic)

    def get(self, n: int) -> dict[str, Any] | None:
        return self.elements.get(n)

    def __len__(self) -> int:
        return len(self.elements)

    @property
    def content_hash(self) -> str:
        parts = [
            f"{n}:{el.get('role')}:{_primary_name(el)}:{el.get('value','')}:{el.get('enabled',True)}:{el.get('layer','')}"
            for n, el in self.elements.items()
        ]
        return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]

    def prompt_lines(self, *, space: str = "pixels", limit: int = MAX_ELEMENTS) -> list[str]:
        """Render compact prompt lines: `#2 button "Search" (in open dialog) @734,144`."""
        out: list[str] = []
        for n, el in list(self.elements.items())[:limit]:
            cx = int(el["x"]) + int(el["w"]) // 2
            cy = int(el["y"]) + int(el["h"]) // 2
            if space == "norm1000":
                cx = round(cx * 1000 / max(1, self.width))
                cy = round(cy * 1000 / max(1, self.height))
            role = _friendly_role(str(el.get("role") or ""))
            name = _primary_name(el)
            line = f"#{n} {role}"
            if name:
                line += " " + quote_arg(name[:PROMPT_VALUE_CHARS])
            val = el.get("value")
            if isinstance(val, str) and val and val != name:
                line += " = " + quote_arg(val[:PROMPT_VALUE_CHARS])
            if el.get("enabled") is False:
                line += " (disabled)"
            if el.get("layer") in LAYERS:
                line += f" (in open {el['layer']})"
            out.append(f"{line} @{cx},{cy}")
        return out


def build_element_table(
    raw_elements: list[Mapping[str, Any]],
    *,
    width: int,
    height: int,
    table_id: str = "",
    frame_seq: int = 0,
) -> ElementTable:
    """Validate, scrub, layer-sort, and 1-index an AX snapshot from `sidecar` or a client."""
    if width <= 0 or height <= 0:
        raise ValueError("Frame dimensions must be positive")
    if len(raw_elements) > MAX_WIRE_ELEMENTS:
        raw_elements = raw_elements[:MAX_WIRE_ELEMENTS]
        was_wire_capped = True
    else:
        was_wire_capped = False

    normalized_rows: list[tuple[int, int, dict[str, Any]]] = []
    for idx, raw in enumerate(raw_elements):
        if not isinstance(raw, Mapping):
            continue
        role = clean_ax_text(raw.get("role") or raw.get("control_type"))
        if not role:
            continue
        rect = raw.get("rect") if isinstance(raw.get("rect"), Mapping) else raw
        try:
            x = int(rect.get("x", 0))
            y = int(rect.get("y", 0))
            ew = int(rect.get("w", 0))
            eh = int(rect.get("h", 0))
        except (TypeError, ValueError):
            continue
        if ew <= 0 or eh <= 0:
            continue
        cx, cy = x + ew // 2, y + eh // 2
        if not (0 <= cx < width and 0 <= cy < height):
            continue

        row: dict[str, Any] = {"role": role[:64], "x": x, "y": y, "w": ew, "h": eh}
        for key in TEXT_KEYS:
            cleaned = clean_ax_text(raw.get(key))
            if cleaned:
                row[key] = cleaned
        # Never retain password/secure field values
        if _is_secure_role_or_label(role, row):
            row.pop("value", None)
        if raw.get("enabled") is False:
            row["enabled"] = False
        layer = str(raw.get("layer") or "").strip().lower()
        if layer in LAYERS:
            row["layer"] = layer
            priority = LAYER_PRIORITY[layer]
        elif row.get("dialog"):
            row["layer"] = "dialog"
            priority = LAYER_PRIORITY["dialog"]
        else:
            priority = 10

        enabled_rank = 0 if row.get("enabled", True) is not False else 1
        normalized_rows.append(((priority * 2) + enabled_rank, idx, row))

    # Open top-layer menus/popovers/sheets/dialogs come first; preserve document order within same tier
    normalized_rows.sort(key=lambda item: (item[0], item[1]))
    elements: dict[int, dict[str, Any]] = {}
    for new_n, (_prio, _orig_idx, row) in enumerate(normalized_rows[:MAX_ELEMENTS], start=1):
        row_with_id = dict(row)
        row_with_id["n"] = new_n
        elements[new_n] = row_with_id

    truncated = was_wire_capped or (len(normalized_rows) > MAX_ELEMENTS)
    tid = table_id or f"tbl_{frame_seq}_{len(elements)}"
    return ElementTable(
        table_id=tid,
        frame_seq=frame_seq,
        width=width,
        height=height,
        elements=elements,
        truncated=truncated,
    )


def verify_target_not_stale(
    cached: Mapping[str, Any],
    live: Mapping[str, Any] | None,
    *,
    tolerance_px: int = 24,
) -> None:
    """Re-verify an element's role, primary label, and position right before acting."""
    if not live:
        raise StaleTargetError("stale_target: element disappeared before action")

    cached_role = _friendly_role(str(cached.get("role") or cached.get("control_type") or ""))
    live_role = _friendly_role(str(live.get("role") or live.get("control_type") or ""))
    if cached_role != live_role:
        raise StaleTargetError(f"stale_target: role changed from {cached_role!r} to {live_role!r}")

    cached_name = clean_ax_text(_primary_name(cached)) or ""
    live_clean_map = {k: clean_ax_text(live.get(k)) or "" for k in ("title", "label", "name", "placeholder")}
    live_name = next((v for v in live_clean_map.values() if v), "")
    if cached_name and live_name and normalize_visible_text(cached_name) != normalize_visible_text(live_name):
        raise StaleTargetError(f"stale_target: label changed from {cached_name!r} to {live_name!r}")

    c_rect = cached.get("rect") if isinstance(cached.get("rect"), Mapping) else cached
    l_rect = live.get("rect") if isinstance(live.get("rect"), Mapping) else live
    cx_old = int(c_rect.get("x", 0)) + int(c_rect.get("w", 0)) // 2
    cy_old = int(c_rect.get("y", 0)) + int(c_rect.get("h", 0)) // 2
    cx_new = int(l_rect.get("x", 0)) + int(l_rect.get("w", 0)) // 2
    cy_new = int(l_rect.get("y", 0)) + int(l_rect.get("h", 0)) // 2
    if abs(cx_old - cx_new) > tolerance_px or abs(cy_old - cy_new) > tolerance_px:
        raise StaleTargetError(
            f"stale_target: element center moved from ({cx_old},{cy_old}) to ({cx_new},{cy_new})"
        )
