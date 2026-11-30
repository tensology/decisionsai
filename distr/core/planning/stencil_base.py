"""Read the project's optional base for stencil rendering."""
import base64
import json
import re

from distr.core.workspace_memory.paths import companion_root

_COLOURS = ("background", "surface", "ink", "muted", "line", "accent", "accentInk", "header", "headerInk", "footer", "footerInk")
_FONT_TYPES = {".woff2": "woff2", ".woff": "woff", ".otf": "otf", ".ttf": "ttf"}
_FONT_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9 _-]{0,59}")


def read_stencil_base(project_id: int | None) -> dict | None:
    if not project_id:
        return None
    try:
        root = companion_root("projects", project_id).resolve()
        path = (root / "stencil-base.json").resolve()
        if not path.is_relative_to(root) or path.stat().st_size > 32_000:
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return None
        name, shell = raw.get("name"), raw.get("shell")
        if not isinstance(name, str) or not name.strip() or not isinstance(shell, str) or len(shell) > 12_000:
            return None
        theme = raw.get("theme")
        if not isinstance(theme, dict):
            return None
        font, display_font = theme.get("font"), theme.get("displayFont")
        if not all(isinstance(value, str) and _FONT_NAME.fullmatch(value) for value in (font, display_font)):
            return None
        colours = {key: theme.get(key) for key in _COLOURS}
        if not all(isinstance(value, str) and re.fullmatch(r"#[\da-fA-F]{6}", value) for value in colours.values()):
            return None
        faces = []
        files = raw.get("fonts", [])
        for row in files[:6] if isinstance(files, list) else []:
            if not isinstance(row, dict) or row.get("family") not in (font, display_font) or row.get("weight") not in (400, 500, 600, 700):
                continue
            file = row.get("path")
            if not isinstance(file, str):
                continue
            try:
                asset = (root / file).resolve()
                kind = _FONT_TYPES.get(asset.suffix.lower())
                if asset.is_relative_to(root) and kind and 0 < asset.stat().st_size <= 350_000:
                    data = base64.b64encode(asset.read_bytes()).decode("ascii")
                    faces.append({"family": row["family"], "weight": row["weight"], "url": f"data:font/{kind};base64,{data}"})
            except OSError:
                continue
        return {"name": name[:120], "shell": shell, "theme": {**colours, "font": font, "displayFont": display_font}, "fonts": faces}
    except (OSError, UnicodeError, ValueError, RuntimeError):
        return None
