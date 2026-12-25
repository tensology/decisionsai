"""DESIGN.md parsing, token helpers, WCAG colour math, and generation from HTML."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[3]

SECTION_ORDER = (
    "Overview",
    "Colors",
    "Typography",
    "Layout",
    "Elevation & Depth",
    "Shapes",
    "Motion & Micro-interaction",
    "Voice & Content Strategy",
    "Components",
    "Do's and Don'ts",
)
SECTION_ALIASES = {
    "brand & style": "Overview",
    "layout & spacing": "Layout",
    "elevation": "Elevation & Depth",
    "motion & micro-interactions": "Motion & Micro-interaction",
    "motion": "Motion & Micro-interaction",
}
TOKEN_GROUPS = ("colors", "typography", "rounded", "spacing", "motion", "components")
META_KEYS = {"version", "name", "description", "omitted", "studio"}

_HEX_RE = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{4}|[0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")
_RGB_RE = re.compile(r"^rgba?\(\s*([0-9.]+)\s*[, ]\s*([0-9.]+)\s*[, ]\s*([0-9.]+)(?:\s*[,/]\s*([0-9.]+))?\s*\)$", re.I)
_OKLCH_RE = re.compile(r"^oklch\(", re.I)
_NAMED = {
    "transparent", "black", "white", "red", "green", "blue", "orange", "yellow", "purple",
    "gray", "grey", "silver", "navy", "teal", "lime", "aqua", "maroon", "olive", "fuchsia",
}
_STUDIO_VAR_RE = re.compile(r"(--studio-[a-z0-9-]+)\s*:\s*([^;]+);")


def normalise_space(value: Any) -> str:
    return " ".join(str(value or "").split())


def extract_studio_tokens(html: str) -> dict[str, str]:
    """Extract every ``--studio-*: value;`` declaration from HTML/CSS text."""
    tokens: dict[str, str] = {}
    for match in _STUDIO_VAR_RE.finditer(html or ""):
        name = match.group(1).strip()
        value = normalise_space(match.group(2)).rstrip(";").strip()
        tokens[name] = value
    return dict(sorted(tokens.items()))


def is_colour(value: Any) -> bool:
    text = str(value or "").strip()
    if not text:
        return False
    low = text.lower()
    return bool(_HEX_RE.match(text) or _RGB_RE.match(text) or _OKLCH_RE.match(text) or low in _NAMED)


def _hex_to_rgb(value: str) -> tuple[int, int, int] | None:
    text = value.lstrip("#")
    if len(text) == 3:
        text = "".join(c * 2 for c in text)
    elif len(text) == 4:
        text = "".join(c * 2 for c in text[:3])
    elif len(text) == 8:
        text = text[:6]
    if len(text) != 6:
        return None
    try:
        return int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16)
    except ValueError:
        return None


def parse_colour(value: Any) -> tuple[tuple[float, float, float], float] | None:
    """Return ((r,g,b) 0-255, alpha 0-1) or None for unsupported colour syntaxes."""
    text = str(value or "").strip()
    if _HEX_RE.match(text):
        rgb = _hex_to_rgb(text)
        return (tuple(float(c) for c in rgb), 1.0) if rgb else None
    match = _RGB_RE.match(text)
    if match:
        r, g, b = (float(match.group(i)) for i in (1, 2, 3))
        alpha = float(match.group(4)) if match.group(4) is not None else 1.0
        return ((r, g, b), max(0.0, min(1.0, alpha)))
    low = text.lower()
    named = {"white": (255, 255, 255), "black": (0, 0, 0), "red": (255, 0, 0), "green": (0, 128, 0),
             "blue": (0, 0, 255), "orange": (255, 165, 0), "yellow": (255, 255, 0), "purple": (128, 0, 128),
             "gray": (128, 128, 128), "grey": (128, 128, 128), "silver": (192, 192, 192),
             "navy": (0, 0, 128), "teal": (0, 128, 128), "lime": (0, 255, 0), "aqua": (0, 255, 255),
             "maroon": (128, 0, 0), "olive": (128, 128, 0), "fuchsia": (255, 0, 255)}
    if low in named:
        return (tuple(float(c) for c in named[low]), 1.0)
    return None


def blend(colour: tuple[tuple[float, float, float], float], backdrop: tuple[float, float, float]) -> tuple[float, float, float]:
    (r, g, b), alpha = colour
    br, bg, bb = backdrop
    return (r * alpha + br * (1 - alpha), g * alpha + bg * (1 - alpha), b * alpha + bb * (1 - alpha))


def relative_luminance(rgb: tuple[float, float, float]) -> float:
    def channel(v: float) -> float:
        s = v / 255.0
        return s / 12.92 if s <= 0.03928 else ((s + 0.055) / 1.055) ** 2.4

    r, g, b = (channel(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(fg: Any, bg: Any, *, backdrop: str = "#1b2140") -> float | None:
    front = parse_colour(fg)
    back = parse_colour(bg)
    if front is None or back is None:
        return None
    base = parse_colour(backdrop)
    base_rgb = base[0] if base else (0.0, 0.0, 0.0)
    back_rgb = blend(back, base_rgb) if back[1] < 1.0 else back[0]
    front_rgb = blend(front, back_rgb) if front[1] < 1.0 else front[0]
    l1 = relative_luminance(front_rgb)
    l2 = relative_luminance(back_rgb)
    lighter, darker = max(l1, l2), min(l1, l2)
    return round((lighter + 0.05) / (darker + 0.05), 2)


def split_frontmatter(text: str) -> tuple[dict[str, Any] | None, str, str | None]:
    """Return (frontmatter dict, body markdown, error)."""
    if not str(text or "").startswith("---"):
        return None, str(text or ""), "design file has no YAML front matter"
    end = text.find("\n---", 3)
    if end == -1:
        return None, str(text or ""), "front matter is not terminated"
    block = text[3:end].lstrip("\r\n")
    body = text[end + 4:]
    try:
        import yaml

        data = yaml.safe_load(block)
    except Exception as exc:  # noqa: BLE001
        return None, body, f"front matter YAML is invalid: {exc}"
    if not isinstance(data, dict):
        return None, body, "front matter must be a YAML mapping"
    return data, body, None


def parse_design_md(path_or_text: str | Path) -> dict[str, Any]:
    """Parse a DESIGN.md file path or raw text into front matter + body sections."""
    text = ""
    if isinstance(path_or_text, Path):
        text = path_or_text.read_text(encoding="utf-8")
    elif isinstance(path_or_text, str) and "\n" not in path_or_text and len(path_or_text) < 400:
        candidate = Path(path_or_text)
        try:
            text = candidate.read_text(encoding="utf-8") if candidate.is_file() else path_or_text
        except OSError:
            text = path_or_text
    else:
        text = str(path_or_text)
    front, body, error = split_frontmatter(text)
    sections: dict[str, str] = {}
    order: list[str] = []
    current = ""
    buffer: list[str] = []
    for line in body.splitlines():
        match = re.match(r"^##\s+(.+?)\s*$", line)
        if match:
            if current:
                sections[current] = "\n".join(buffer).strip()
            current = canonical_section(match.group(1))
            order.append(current)
            buffer = []
        else:
            buffer.append(line)
    if current:
        sections[current] = "\n".join(buffer).strip()
    return {"front": front or {}, "body": body, "sections": sections, "order": order,
            "error": error, "text": text}


def canonical_section(name: str) -> str:
    low = str(name or "").strip()
    return SECTION_ALIASES.get(low.lower(), low)


def flatten_tokens(front: dict[str, Any], *, prefix: str = "") -> dict[str, Any]:
    return _flatten(front, prefix)


def _flatten(node: Any, prefix: str = "") -> dict[str, Any]:
    out: dict[str, Any] = {}
    if not isinstance(node, dict):
        return out
    for key, value in node.items():
        if key in META_KEYS:
            continue
        path = f"{prefix}.{key}" if prefix else str(key)
        if isinstance(value, dict) and not _is_typography(value) and not _is_motion(value):
            out.update(_flatten(value, path))
        else:
            out[path] = value
    return out


def _is_typography(value: dict[str, Any]) -> bool:
    return any(k in value for k in ("fontFamily", "fontSize", "fontWeight", "lineHeight", "letterSpacing"))


def _is_motion(value: dict[str, Any]) -> bool:
    return any(k in value for k in ("duration", "timingFunction", "delay"))


_REF_RE = re.compile(r"^\{([a-zA-Z0-9_.-]+)\}$")


def resolve_references(value: Any, front: dict[str, Any]) -> Any:
    """Resolve ``{group.token}`` token references against front matter."""
    if isinstance(value, dict):
        return {k: resolve_references(v, front) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve_references(v, front) for v in value]
    if isinstance(value, str):
        match = _REF_RE.match(value.strip())
        if not match:
            return value
        path = match.group(1)
        node: Any = front
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                return value
            node = node[part]
        return node
    return value


def missing_references(front: dict[str, Any]) -> list[tuple[str, str]]:
    """List (component.path, unresolved reference) pairs under components."""
    missing: list[tuple[str, str]] = []
    components = front.get("components") if isinstance(front.get("components"), dict) else {}
    for comp_name, comp in components.items():
        if not isinstance(comp, dict):
            continue
        for prop, value in comp.items():
            if isinstance(value, str):
                match = _REF_RE.match(value.strip())
                if match:
                    path = match.group(1)
                    node: Any = front
                    for part in path.split("."):
                        if not isinstance(node, dict) or part not in node:
                            missing.append((f"components.{comp_name}.{prop}", path))
                            break
                        node = node[part]
    return missing


# ------------------------------------------------------------------ generation from HTML

_COLOUR_LIT_RE = re.compile(r"#[0-9a-fA-F]{3,8}\b|rgba?\([^)]+\)|oklch\([^)]+\)")
_FONT_FAMILY_RE = re.compile(r"font-family\s*:\s*([^;]+);", re.I)
_RADIUS_RE = re.compile(r"border-radius\s*:\s*([0-9.]+)(px|rem|em)", re.I)
_SPACING_RE = re.compile(r"(?:padding|margin|gap)\s*:\s*([^;]+);", re.I)
_FONT_SIZE_RE = re.compile(r"font-size\s*:\s*([0-9.]+)(px|rem|em)", re.I)


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-") or "token"


def generate_design_md(html: str, *, name: str = "Captured Design", source_url: str = "",
                       overview: str = "") -> str:
    """Build a lint-clean DESIGN.md from arbitrary HTML/CSS text."""
    studio = extract_studio_tokens(html)
    html_without_vars = _STUDIO_VAR_RE.sub("", html or "")
    colours: list[str] = [normalise_space(v) for v in studio.values() if is_colour(v)]
    colours += [normalise_space(c) for c in _COLOUR_LIT_RE.findall(html_without_vars)]
    colour_tokens: dict[str, str] = {}
    seen: set[str] = set()
    for raw, var_name in [(v, k) for k, v in studio.items() if is_colour(v)] + [(c, "") for c in colours]:
        key = raw.lower()
        if key in seen:
            continue
        seen.add(key)
        token_name = _slug(var_name.replace("--studio-", "") if var_name else f"color-{len(colour_tokens) + 1}")
        if token_name in colour_tokens:
            token_name = f"{token_name}-{len(colour_tokens) + 1}"
        colour_tokens[token_name] = raw if raw.startswith(("#", "rgb", "oklch")) else raw
        if len(colour_tokens) >= 12:
            break
    if not colour_tokens:
        colour_tokens["text"] = "#111111"
        colour_tokens["bg"] = "#ffffff"

    fonts: list[str] = []
    for family in _FONT_FAMILY_RE.findall(html or ""):
        first = family.split(",")[0].strip().strip("\"'")
        if first and first.lower() not in {"inherit", "initial"} and first not in fonts:
            fonts.append(first)
    font_primary = fonts[0] if fonts else "system-ui"
    font_secondary = fonts[1] if len(fonts) > 1 else "monospace"

    sizes: list[str] = []
    for value, unit in _FONT_SIZE_RE.findall(html or ""):
        token = f"{value}{unit}"
        if token not in sizes:
            sizes.append(token)
    body_size = sizes[0] if sizes else "14px"
    heading_size = sorted(sizes, key=lambda s: float(re.match(r"[0-9.]+", s).group(0)), reverse=True)[0] if sizes else "24px"

    radii: list[str] = []
    for value, unit in _RADIUS_RE.findall(html or ""):
        token = f"{value}{unit}"
        if token not in radii:
            radii.append(token)
    rounded: dict[str, str] = {}
    if radii:
        rounded["sm"] = radii[0]
        if len(radii) > 1:
            rounded["md"] = radii[1]
    else:
        rounded["sm"] = "8px"

    spacing_values: list[str] = []
    for block in _SPACING_RE.findall(html or ""):
        for value in re.findall(r"([0-9.]+)(px|rem|em)", block):
            token = f"{value[0]}{value[1]}"
            if token not in spacing_values and token != "0px":
                spacing_values.append(token)
    spacing = {f"s{index + 1}": token for index, token in enumerate(spacing_values[:4])} or {"sm": "8px", "md": "16px"}

    front: dict[str, Any] = {
        "version": "alpha",
        "name": name,
        "description": f"Design tokens captured from {source_url or 'HTML input'}.",
        "colors": colour_tokens,
        "typography": {
            "body": {"fontFamily": font_primary, "fontSize": body_size},
            "heading": {"fontFamily": font_primary, "fontSize": heading_size},
            "mono": {"fontFamily": font_secondary, "fontSize": body_size},
        },
        "rounded": rounded,
        "spacing": spacing,
        "motion": {"fast": {"duration": "150ms", "timingFunction": "ease-out"}},
        "studio": studio,
    }
    cta_bg = colour_tokens.get("accent") or next(iter(colour_tokens.values()))
    if cta_bg.startswith(("#", "rgb", "oklch")):
        rose = contrast_ratio("#ffffff", cta_bg) or 0.0
        text_on_cta = "#ffffff" if rose >= (contrast_ratio("#000000", cta_bg) or 0.0) else "#000000"
        if not is_colour(text_on_cta):
            text_on_cta = "#ffffff"
    else:
        text_on_cta = "#ffffff"
    first_colour_key = next(iter(colour_tokens))
    front["components"] = {
        "primary-action": {
            "backgroundColor": f"{{colors.{first_colour_key}}}",
            "textColor": text_on_cta,
            "rounded": f"{{rounded.sm}}",
            "padding": spacing.get("s1", spacing.get("sm", "8px")),
        }
    }

    import yaml

    front_yaml = yaml.safe_dump(front, sort_keys=False, allow_unicode=True).strip()
    overview_text = overview or (
        f"Design system captured from {source_url or 'the provided page'}. Tokens were extracted from "
        "CSS custom properties and computed colour/typography values; prose below explains how to apply them."
    )
    body = f"""## Overview

{overview_text}

## Colors

The palette below is the complete allowed set for this design. Components reference tokens by name; do not
hardcode one-off colours outside this list.

## Typography

Two families carry the hierarchy: `{font_primary}` for UI text and `{font_secondary}` for code/metadata.
Keep sizes on the scale above and avoid introducing new font families without updating this file.

## Layout

Spacing follows the scale above. Use the existing tokens for padding and gaps instead of raw pixel values.

## Shapes

Rounded corners use the `rounded` tokens. Prefer the smallest token that fits the surface.

## Motion & Micro-interaction

Micro-interactions use the `fast` timing token. Avoid bespoke durations; if a new one is needed, add it here.

## Voice & Content Strategy

Labels are short, factual, and sentence case. Errors state what happened and what to do next; no marketing tone.

## Components

Components reference tokens with `{{group.token}}` syntax. Adding a component means adding its token mapping here.

## Do's and Don'ts

- Do reuse tokens from this file; do not introduce colours or spacing outside it.
- Do keep `:focus-visible` outlines visible.
- Don't use raw hex values in component code when a token exists.
"""
    return f"---\n{front_yaml}\n---\n\n{body}"
