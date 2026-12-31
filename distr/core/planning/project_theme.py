"""Derive a base template from the project's own design decisions.

The library shipped a base template I invented. The project already has one - its
real colours, type and shell - and that is what a stencil should inherit, so the
render looks like the product rather than a generic wireframe.

Sources, in order of reliability:

1. **CSS custom properties** (`:root { --accent: #2563eb }`) - the clearest signal,
   and most design systems have them.
2. **A Tailwind config** - `theme.extend.colors` and `fontFamily`.
3. **The base template's shell** - which landmarks it declares.

Best-effort and fail-closed: nothing found means no derived base template, and the
shipped default is used unchanged. A wrong theme is worse than a generic one.
"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger(__name__)

MAX_FILES = 300
MAX_CSS_BYTES = 400_000
_SKIP_DIRS = {
    "node_modules", ".git", "dist", "build", "__pycache__", ".next", ".nuxt",
    "venv", ".venv", "coverage", "out", "target", "vendor", "vendors",
    "artifacts", "staticfiles", "collected_static",
}

# The project's name for a decision -> ours. Ordered, first match wins.
_COLOUR_ALIASES = {
    "color.accent": ("--accent", "--primary", "--brand", "--color-primary", "--accent-color"),
    "color.ink": ("--text", "--foreground", "--ink", "--color-text", "--body-color"),
    "color.muted": ("--muted", "--muted-foreground", "--subtle", "--text-muted"),
    "color.line": ("--border", "--line", "--border-color", "--divider"),
    "color.surface": ("--card", "--surface", "--panel", "--bg-card"),
    "color.background": ("--background", "--bg", "--page-bg", "--bg-light-start"),
    "color.danger": ("--danger", "--error", "--destructive", "--red"),
}

_VAR = re.compile(r"--([a-z0-9-]+)\s*:\s*([^;{}]{1,80});", re.IGNORECASE)
_FONT_FAMILY = re.compile(r"font-family\s*:\s*([^;{}]{3,120});", re.IGNORECASE)
_HEX = re.compile(r"^#[0-9a-f]{3,8}$", re.IGNORECASE)
_RGB = re.compile(r"^rgba?\([0-9 ,.%]{3,40}\)$", re.IGNORECASE)
_HSL = re.compile(r"^hsla?\([0-9 ,.%deg]{3,40}\)$", re.IGNORECASE)


def _is_theme_candidate(path: Path) -> bool:
    name = path.name.lower()
    if path.suffix.lower() == ".css":
        return True
    if name.startswith("tailwind.config"):
        return True
    if path.suffix.lower() == ".json" and any(tok in name for tok in ("brand-color", "brand_color", "design-token", "design_token", "theme-token", "tokens")):
        return True
    return False


def _walk(root: Path) -> list[Path]:
    out: list[Path] = []
    try:
        for path in root.rglob("*"):
            if len(out) >= MAX_FILES:
                break
            if not path.is_file():
                continue
            if any(part in _SKIP_DIRS or part.startswith(".") for part in path.relative_to(root).parts):
                continue
            if _is_theme_candidate(path):
                out.append(path)
    except Exception:
        logger.debug("project-theme: could not walk %s", root, exc_info=True)
    return out


def _is_colour(value: str) -> bool:
    text = (value or "").strip()
    return bool(_HEX.match(text) or _RGB.match(text) or _HSL.match(text))


def _css_variables(root: Path, files: Iterable[Path]) -> dict[str, str]:
    """Every `--name: value` the project declares, plus a font family."""
    found: dict[str, str] = {}
    def _css_rank(p: Path) -> tuple[int, int, str]:
        low = str(p).lower()
        is_admin_or_email = 1 if ("/admin/" in low or "/emails/" in low or "/mailer/" in low) else 0
        is_token_or_frontend = 0 if ("token" in p.name.lower() or "/frontend/" in low) else 1
        return (is_admin_or_email, is_token_or_frontend, low)
    # Prefer storefront/frontend token files over Django admin or email CSS.
    ordered = sorted(
        (p for p in files if p.suffix.lower() == ".css"),
        key=_css_rank,
    )
    for path in ordered:
        try:
            if path.stat().st_size > MAX_CSS_BYTES:
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for name, value in _VAR.findall(text):
            found.setdefault(f"--{name.lower()}", value.strip())
        if "--font" not in found:
            for match in _FONT_FAMILY.finditer(text):
                fam = match.group(1).strip()
                low_fam = fam.lower()
                if "var(" in low_fam or "monospace" in low_fam or "courier" in low_fam or low_fam in {"inherit", "initial", "unset", "revert"}:
                    continue
                found["--font"] = fam
                break
    return found


def _tailwind(root: Path, files: Iterable[Path]) -> dict[str, Any]:
    """`theme.extend.colors` / `fontFamily` from a Tailwind config, if present."""
    out: dict[str, Any] = {}
    for path in files:
        if not path.name.startswith("tailwind.config"):
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")[:60_000]
        except OSError:
            continue
        for key in ("accent", "primary", "brand", "background", "foreground", "card", "border", "muted"):
            match = re.search(rf"""\b{key}\s*:\s*['"](#[0-9a-fA-F]{{3,8}})['"]""", text)
            if match:
                out.setdefault(key, match.group(1))
        fonts = re.search(r"fontFamily\s*:\s*\{([^}]{0,300})\}", text)
        if fonts:
            out.setdefault("fontFamily", fonts.group(1))
    return out


def _brand_json(files: Iterable[Path]) -> dict[str, str]:
    """Read brand-colors.json / design-tokens.json when present."""
    import json
    out: dict[str, str] = {}
    for path in files:
        if path.suffix.lower() != ".json":
            continue
        try:
            if path.stat().st_size > 100_000:
                continue
            data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        brand = data.get("brand") if isinstance(data.get("brand"), dict) else data
        for key, target in (
            ("blue", "color.accent"),
            ("primary", "color.accent"),
            ("accent", "color.accent"),
            ("ink", "color.ink"),
            ("foreground", "color.ink"),
            ("on-blue", "color.surface"),
            ("surface", "color.surface"),
            ("background", "color.background"),
        ):
            val = brand.get(key)
            if isinstance(val, str) and _is_colour(val):
                out.setdefault(target, val.strip())
    return out


def _tokens(vars_: dict[str, str], tailwind: dict[str, Any], brand_json: dict[str, str] | None = None) -> dict[str, Any]:
    tokens: dict[str, Any] = {}
    # Explicit brand-colors.json / design-tokens.json is highest-confidence storefront identity.
    for ours, value in (brand_json or {}).items():
        if value and _is_colour(str(value)):
            tokens[ours] = str(value)
    for ours, aliases in _COLOUR_ALIASES.items():
        if ours in tokens:
            continue
        for alias in aliases:
            value = vars_.get(alias)
            if value and _is_colour(value):
                tokens[ours] = value
                break
    # Tailwind is a fallback for anything CSS did not state.
    for key, ours in (
        ("accent", "color.accent"), ("primary", "color.accent"), ("brand", "color.accent"),
        ("foreground", "color.ink"), ("muted", "color.muted"), ("border", "color.line"),
        ("card", "color.surface"), ("background", "color.background"),
    ):
        value = tailwind.get(key)
        if value and ours not in tokens and _is_colour(str(value)):
            tokens[ours] = str(value)
    font = vars_.get("--font")
    if not font and tailwind.get("fontFamily"):
        m = re.search(r"sans\s*:\s*\[([^\]]+)\]", str(tailwind["fontFamily"]))
        if m:
            parts = [p.strip().strip("'\"") for p in m.group(1).split(",") if p.strip()]
            if parts:
                font = ", ".join(parts)
    if font:
        tokens["font.family"] = font[:120]
    return tokens


def derive_base_template(root: str | Path) -> dict[str, Any] | None:
    """A base-template manifest from the project's own design decisions.

    Returns None when the project states nothing usable - a wrong theme is worse
    than a generic one.
    """
    project = Path(str(root or "")).expanduser()
    if not str(root or "").strip() or not project.is_dir():
        return None

    files = _walk(project)
    vars_ = _css_variables(project, files)
    tailwind = _tailwind(project, files)
    brand_json = _brand_json(files)
    tokens = _tokens(vars_, tailwind, brand_json)

    if len(tokens) < 2:
        logger.info("project-theme: %s states too little to derive a base template", project)
        return None

    name = re.sub(r"[^a-z0-9]+", "-", project.name.lower()).strip("-") or "project"
    return {
        "name": f"{name}-base",
        "kind": "base-template",
        "title": f"{project.name} base template",
        "scope": "global",
        "tags": ["base", "tokens", "derived"],
        "description": (
            "Derived from this project's own CSS custom properties"
            + (" and Tailwind config" if tailwind else "")
            + ". Review it; it is a reading of the project, not a spec."
        ),
        "wire": f'screen "{project.name} base"\n  heading "{project.name}"\n  text "Tokens read from the project."',
        "config": {"tokens": tokens},
    }


def save_as_project_entry(root: str | Path, planning_root: str | Path) -> dict[str, Any]:
    """Derive the base template and write it into the project's planning library."""
    manifest = derive_base_template(root)
    if manifest is None:
        return {"saved": False, "reason": "nothing to derive"}
    try:
        from distr.core.planning import plan_store
        from distr.core.planning.library import parse_manifest

        entry = parse_manifest(manifest, source="user")
        if entry is None:
            return {"saved": False, "reason": "derived manifest was unusable"}
        result = plan_store.save_project_entry(planning_root, entry)
        return {**result, "name": entry.name, "tokens": manifest["config"]["tokens"]}
    except Exception as exc:
        logger.warning("project-theme: could not save the derived base template", exc_info=True)
        return {"saved": False, "reason": str(exc)}
