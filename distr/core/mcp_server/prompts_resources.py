"""Prompt rendering and resource reading for the MCP registry."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .registry import Registry, ResourceSpec

PROJECT_ROOT = Path(__file__).resolve().parents[3]
_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z0-9_\-]+)\s*\}\}")


def list_prompt_specs(reg: Registry) -> list[dict[str, Any]]:
    return [
        {
            "name": p.name,
            "description": p.description,
            "arguments": [
                {"name": str(a.get("name") or ""), "required": bool(a.get("required", False)),
                 "description": str(a.get("description") or "")}
                for a in p.arguments
                if a.get("name")
            ],
        }
        for p in sorted(reg.prompts.values(), key=lambda x: x.name)
    ]


def render_prompt(reg: Registry, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """Return ``{description, messages:[{role, text}]}`` for a registry prompt."""
    spec = reg.prompts.get(str(name or "").strip())
    if spec is None:
        raise KeyError(f"unknown prompt {name!r}")
    args = {str(k): str(v) for k, v in (arguments or {}).items() if v is not None}
    for arg in spec.arguments:
        arg_name = str(arg.get("name") or "")
        if arg.get("required") and not args.get(arg_name):
            raise ValueError(f"prompt {name!r} requires argument {arg_name!r}")

    def _sub(match: re.Match[str]) -> str:
        key = match.group(1)
        return args.get(key, "")

    text = _PLACEHOLDER.sub(_sub, spec.template)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return {
        "name": spec.name,
        "description": spec.description,
        "messages": [{"role": "user", "text": text}],
    }


def list_resource_specs(reg: Registry) -> list[dict[str, Any]]:
    return [
        {"name": r.name, "uri": r.uri, "description": r.description, "mimeType": r.mimeType}
        for r in sorted(reg.resources.values(), key=lambda x: x.name)
    ]


def _snapshot(reg: Registry) -> str:
    payload: dict[str, Any] = {
        "server": reg.meta.get("serverName", "decisions"),
        "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "registryVersion": reg.meta.get("registryVersion"),
        "tools": sorted(t.name for t in reg.tools.values()),
        "groups": sorted(reg.groups),
        "prompts": sorted(reg.prompts),
    }
    try:
        from distr.core.skills.router import build_index

        payload["skills_indexed"] = build_index()
    except Exception:
        payload["skills_indexed"] = None
    return json.dumps(payload, default=str)


def read_resource(reg: Registry, uri: str) -> dict[str, Any]:
    """Return ``{name, uri, mimeType, text, truncated}`` for a registry resource."""
    spec: ResourceSpec | None = reg.resources.get(str(uri or ""))
    if spec is None:
        raise KeyError(f"unknown resource {uri!r}")

    if spec.impl == "snapshot":
        text = _snapshot(reg)
    elif spec.path:
        path = Path(spec.path)
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise FileNotFoundError(f"resource file missing: {spec.path}") from exc
        text = raw.decode("utf-8", errors="replace")
    else:
        text = ""

    truncated = False
    raw_bytes = text.encode("utf-8")
    if len(raw_bytes) > spec.maxBytes:
        truncated = True
        note = f"\n\n[truncated: {len(raw_bytes)} bytes; showing first {spec.maxBytes}]"
        text = raw_bytes[: max(0, spec.maxBytes - len(note.encode("utf-8")))].decode("utf-8", errors="ignore") + note

    return {
        "name": spec.name,
        "uri": spec.uri,
        "mimeType": spec.mimeType,
        "text": text,
        "truncated": truncated,
    }
