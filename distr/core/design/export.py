"""DESIGN.md token exporters: Tailwind config, CSS variables, W3C DTCG JSON (with validation)."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .tokens import TOKEN_GROUPS, split_frontmatter


def _front(text: str) -> dict[str, Any]:
    front, _body, _err = split_frontmatter(text)
    return front or {}


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(value).lower()).strip("-")


def _flatten_leaf(node: Any) -> dict[str, str]:
    out: dict[str, str] = {}

    def walk(value: Any, prefix: str) -> None:
        if isinstance(value, dict):
            for key, sub in value.items():
                walk(sub, f"{prefix}.{key}" if prefix else str(key))
        else:
            out[prefix] = str(value)

    walk(node, "")
    return out


def export_tailwind(text: str) -> str:
    front = _front(text)
    colors = _flatten_leaf(front.get("colors") or {})
    typography = _flatten_leaf(front.get("typography") or {})
    rounded = _flatten_leaf(front.get("rounded") or {})
    spacing = _flatten_leaf(front.get("spacing") or {})
    font_families: dict[str, str] = {}
    for name, value in (front.get("typography") or {}).items():
        if isinstance(value, dict) and value.get("fontFamily"):
            font_families[_slug(name)] = str(value["fontFamily"])
    config = {
        "theme": {
            "extend": {
                "colors": {_slug(k): v for k, v in colors.items()},
                "fontFamily": font_families or {"sans": "system-ui, sans-serif"},
                "borderRadius": {_slug(k): v for k, v in rounded.items()},
                "spacing": {_slug(k): v for k, v in spacing.items()},
            }
        }
    }
    return "// Generated from DESIGN.md — do not edit by hand.\nmodule.exports = " + json.dumps(config, indent=2) + ";\n"


def export_css_vars(text: str) -> str:
    front = _front(text)
    lines = ["/* Generated from DESIGN.md — do not edit by hand. */", ":root {"]
    for group in TOKEN_GROUPS:
        node = front.get(group)
        if not isinstance(node, dict) or group == "components":
            continue
        prefix = {"colors": "color", "typography": "font", "rounded": "radius", "spacing": "space",
                  "motion": "motion"}[group]
        for name, value in _flatten_leaf(node).items():
            var = f"--{prefix}-{_slug(name)}"
            lines.append(f"  {var}: {value};")
    lines.append("}")
    return "\n".join(lines) + "\n"


def export_dtcg(text: str) -> str:
    front = _front(text)
    payload: dict[str, Any] = {"$schema": "https://design-tokens.github.io/community-group/format/"}
    for group in ("colors", "typography", "rounded", "spacing", "motion"):
        node = front.get(group)
        if not isinstance(node, dict):
            continue
        if group == "colors":
            payload["colors"] = {_slug(k): {"$value": str(v), "$type": "color"} for k, v in _flatten_leaf(node).items()}
        elif group == "rounded":
            payload["borderRadius"] = {_slug(k): {"$value": str(v), "$type": "dimension"} for k, v in _flatten_leaf(node).items()}
        elif group == "spacing":
            out = {}
            for k, v in _flatten_leaf(node).items():
                val = f"{v}px" if str(v).replace(".", "", 1).isdigit() else str(v)
                out[_slug(k)] = {"$value": val, "$type": "dimension"}
            payload["spacing"] = out
        elif group == "typography":
            out = {}
            for k, v in (node or {}).items():
                if isinstance(v, dict):
                    out[_slug(k)] = {"$value": {kk: vv for kk, vv in v.items()}, "$type": "typography"}
            payload["typography"] = out
        elif group == "motion":
            payload["motion"] = {_slug(k): {"$value": v, "$type": "duration"} for k, v in node.items()}
    return json.dumps(payload, indent=2) + "\n"


def validate_exports(files: dict[str, Path]) -> dict[str, Any]:
    """Validate generated exports: JS syntax (node --check when available), JSON parse, CSS vars sanity."""
    results: dict[str, Any] = {}
    ok = True
    if "tailwind" in files:
        path = files["tailwind"]
        node = shutil.which("node")
        if node:
            proc = subprocess.run([node, "--check", str(path)], capture_output=True, text=True, timeout=20)
            results["tailwind"] = {"syntax": proc.returncode == 0, "checker": "node --check",
                                   "stderr": (proc.stderr or "").strip()[:300]}
            ok = ok and proc.returncode == 0
        else:
            text = path.read_text(encoding="utf-8")
            results["tailwind"] = {"syntax": "module.exports =" in text, "checker": "static"}
            ok = ok and results["tailwind"]["syntax"]
    if "dtcg" in files:
        try:
            data = json.loads(files["dtcg"].read_text(encoding="utf-8"))
            results["dtcg"] = {"json": True, "groups": sorted(k for k in data if not k.startswith("$"))}
        except Exception as exc:
            results["dtcg"] = {"json": False, "error": str(exc)}
            ok = False
    if "css_vars" in files:
        css = files["css_vars"].read_text(encoding="utf-8")
        declared = re.findall(r"--[a-z0-9-]+\s*:", css)
        balanced = css.count("{") == css.count("}")
        results["css_vars"] = {"balanced_braces": balanced, "variables": len(declared)}
        ok = ok and balanced and bool(declared)
    return {"ok": ok, "results": results}


def export_all(text: str, out_dir: str | Path) -> dict[str, Any]:
    directory = Path(out_dir)
    directory.mkdir(parents=True, exist_ok=True)
    files = {
        "tailwind": directory / "tailwind.config.cjs",
        "css_vars": directory / "css-vars.css",
        "dtcg": directory / "tokens.dtcg.json",
    }
    files["tailwind"].write_text(export_tailwind(text), encoding="utf-8")
    files["css_vars"].write_text(export_css_vars(text), encoding="utf-8")
    files["dtcg"].write_text(export_dtcg(text), encoding="utf-8")
    validation = validate_exports(files)
    return {"files": {k: str(v) for k, v in files.items()}, "validation": validation}
