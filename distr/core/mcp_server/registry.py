"""Declarative MCP tool/group/prompt/resource registry.

Loads ``tools/registry/*.yaml`` (kinds: meta, tool, group, prompt, resource,
profile) and is the single source of truth for the DecisionsAI MCP server
surface. Hot-reloads when a YAML file changes (mtime+size signature).

Kill switch: ``DECISIONS_MCP_REGISTRY=off`` makes the server fall back to the
legacy ``NATIVE_TOOLS`` table defined in ``tools.py``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_REGISTRY_DIR = Path(__file__).resolve().parents[3] / "tools" / "registry"
ENV_REGISTRY = "DECISIONS_MCP_REGISTRY"
ENV_PROFILE = "DECISIONS_MCP_PROFILE"
_TRUE_ENABLED = {"1", "true", "yes", "on"}


class RegistryError(RuntimeError):
    """Raised when the registry is malformed or references missing handlers."""


def registry_enabled() -> bool:
    raw = (os.environ.get(ENV_REGISTRY) or "").strip().lower()
    return raw not in {"0", "false", "no", "off"}


@dataclass
class ToolSpec:
    name: str
    description: str = ""
    group: str = "core"
    type: str = "native"
    params: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})
    readOnly: bool = True
    maxBytes: int = 8192
    maxRows: int = 100
    requires_confirmation: bool = False
    allowed_sources: list[str] = field(default_factory=list)

    def to_public(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description, "inputSchema": self.params}

    def to_inspect(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "group": self.group,
            "readOnly": self.readOnly,
            "maxBytes": self.maxBytes,
            "maxRows": self.maxRows,
            "requires_confirmation": self.requires_confirmation,
            "allowed_sources": list(self.allowed_sources),
        }


@dataclass
class PromptSpec:
    name: str
    description: str = ""
    template: str = ""
    arguments: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ResourceSpec:
    name: str
    uri: str
    description: str = ""
    path: str = ""
    impl: str = ""
    mimeType: str = "text/plain"
    maxBytes: int = 65536


@dataclass
class Registry:
    meta: dict[str, Any] = field(default_factory=dict)
    tools: dict[str, ToolSpec] = field(default_factory=dict)
    groups: dict[str, dict[str, Any]] = field(default_factory=dict)
    prompts: dict[str, PromptSpec] = field(default_factory=dict)
    resources: dict[str, ResourceSpec] = field(default_factory=dict)
    profiles: dict[str, dict[str, Any]] = field(default_factory=dict)
    signature: tuple = ()

    @property
    def default_max_bytes(self) -> int:
        return int(self.meta.get("defaultMaxBytes") or 8192)

    @property
    def default_max_rows(self) -> int:
        return int(self.meta.get("defaultMaxRows") or 100)

    @property
    def ignore_unknown_tools(self) -> bool:
        return bool(self.meta.get("ignoreUnknownTools", False))

    def tools_for_profile(self, profile: str | None = None) -> list[ToolSpec]:
        name = resolve_profile_name(profile)
        prof = self.profiles.get(name)
        if prof is None:
            return [t for t in self.tools.values() if t.type == "native"]
        groups = set(prof.get("groups") or [])
        explicit = list(prof.get("tools") or [])
        out = [t for t in self.tools.values() if t.type == "native" and (t.group in groups or t.name in explicit)]
        return out

    def group_names(self) -> list[str]:
        return sorted(self.groups)

    def inspect(self) -> dict[str, Any]:
        return {
            "registryVersion": self.meta.get("registryVersion"),
            "serverName": self.meta.get("serverName", "decisions"),
            "defaultMaxBytes": self.default_max_bytes,
            "profiles": {
                name: {"description": p.get("description") or "", "groups": list(p.get("groups") or [])}
                for name, p in sorted(self.profiles.items())
            },
            "tools": [t.to_inspect() for t in sorted(self.tools.values(), key=lambda x: x.name)],
            "groups": [
                {"name": n, "title": g.get("title") or "", "tools": list(g.get("tools") or [])}
                for n, g in sorted(self.groups.items())
            ],
            "prompts": [
                {"name": p.name, "description": p.description, "arguments": p.arguments}
                for p in sorted(self.prompts.values(), key=lambda x: x.name)
            ],
            "resources": [
                {"name": r.name, "uri": r.uri, "description": r.description, "mimeType": r.mimeType}
                for r in sorted(self.resources.values(), key=lambda x: x.name)
            ],
        }

    def render_markdown(self) -> str:
        lines = [
            "# DecisionsAI MCP tools (generated from tools/registry/*.yaml)",
            "",
            f"Registry version: {self.meta.get('registryVersion')} · default max response: "
            f"{self.default_max_bytes} B",
            "",
            "## Tools",
            "",
            "| Tool | Group | Read-only | Max bytes | Description |",
            "|---|---|---|---|---|",
        ]
        for t in sorted(self.tools.values(), key=lambda x: (x.group, x.name)):
            lines.append(f"| `{t.name}` | {t.group} | {t.readOnly} | {t.maxBytes} | {t.description} |")
        lines += ["", "## Profiles", "", "| Profile | Groups | Description |", "|---|---|---|"]
        for name, p in sorted(self.profiles.items()):
            lines.append(f"| `{name}` | {', '.join(p.get('groups') or [])} | {p.get('description') or ''} |")
        lines += ["", "## Prompts", ""]
        for p in sorted(self.prompts.values(), key=lambda x: x.name):
            args = ", ".join(a.get("name", "") for a in p.arguments) or "—"
            lines.append(f"- `{p.name}` ({args}) — {p.description}")
        lines += ["", "## Resources", ""]
        for r in sorted(self.resources.values(), key=lambda x: x.name):
            lines.append(f"- `{r.uri}` — {r.description}")
        return "\n".join(lines) + "\n"


def resolve_profile_name(profile: str | None = None) -> str:
    name = (profile or os.environ.get(ENV_PROFILE) or "default").strip().lower()
    return name or "default"


_CACHE: dict[str, Any] = {"signature": None, "registry": None}


def _dir_signature(directory: Path) -> tuple:
    if not directory.is_dir():
        return ()
    entries = []
    for path in sorted(directory.glob("*.yaml")) + sorted(directory.glob("*.yml")):
        try:
            st = path.stat()
            entries.append((path.name, st.st_mtime_ns, st.st_size))
        except OSError:
            continue
    return tuple(entries)


def _parse_docs(directory: Path) -> list[dict[str, Any]]:
    import yaml

    docs: list[dict[str, Any]] = []
    for path in sorted(list(directory.glob("*.yaml")) + list(directory.glob("*.yml"))):
        try:
            raw = path.read_text(encoding="utf-8")
        except OSError:
            continue
        for doc in yaml.safe_load_all(raw):
            if isinstance(doc, dict):
                doc.setdefault("_file", path.name)
                docs.append(doc)
    return docs


def load_registry(directory: Path | None = None, *, force: bool = False) -> Registry:
    directory = Path(directory or _REGISTRY_DIR)
    signature = _dir_signature(directory)
    if not force and _CACHE["registry"] is not None and _CACHE["signature"] == signature:
        return _CACHE["registry"]

    reg = Registry(signature=signature)
    docs = _parse_docs(directory)
    default_max_bytes = 8192
    default_max_rows = 100
    for doc in docs:
        kind = str(doc.get("kind") or "").strip().lower()
        if kind == "meta":
            reg.meta.update({k: v for k, v in doc.items() if not str(k).startswith("_")})
            default_max_bytes = int(reg.meta.get("defaultMaxBytes") or default_max_bytes)
            default_max_rows = int(reg.meta.get("defaultMaxRows") or default_max_rows)
    # meta first so defaults apply to tools regardless of file order
    for doc in docs:
        kind = str(doc.get("kind") or "").strip().lower()
        if kind == "tool":
            name = str(doc.get("name") or "").strip()
            if not name:
                raise RegistryError(f"tool without name in {doc.get('_file')}")
            if name in reg.tools:
                raise RegistryError(f"duplicate tool {name!r}")
            reg.tools[name] = ToolSpec(
                name=name,
                description=str(doc.get("description") or "").strip(),
                group=str(doc.get("group") or "core").strip(),
                type=str(doc.get("type") or "native").strip(),
                params=doc.get("params") if isinstance(doc.get("params"), dict)
                else {"type": "object", "properties": {}},
                readOnly=bool(doc.get("readOnly", True)),
                maxBytes=int(doc.get("maxBytes") or default_max_bytes),
                maxRows=int(doc.get("maxRows") or default_max_rows),
                requires_confirmation=bool(doc.get("requires_confirmation", False)),
                allowed_sources=[str(s) for s in (doc.get("allowed_sources") or [])],
            )
        elif kind == "group":
            name = str(doc.get("name") or "").strip()
            if not name:
                raise RegistryError(f"group without name in {doc.get('_file')}")
            reg.groups[name] = {
                "title": str(doc.get("title") or "").strip(),
                "description": str(doc.get("description") or "").strip(),
                "tools": [str(t) for t in (doc.get("tools") or [])],
                "contract": str(doc.get("contract") or "").strip(),
            }
        elif kind == "profile":
            name = str(doc.get("name") or "").strip().lower()
            if not name:
                raise RegistryError(f"profile without name in {doc.get('_file')}")
            reg.profiles[name] = {
                "description": str(doc.get("description") or "").strip(),
                "groups": [str(g) for g in (doc.get("groups") or [])],
                "tools": [str(t) for t in (doc.get("tools") or [])],
            }
        elif kind == "prompt":
            name = str(doc.get("name") or "").strip()
            if not name:
                raise RegistryError(f"prompt without name in {doc.get('_file')}")
            reg.prompts[name] = PromptSpec(
                name=name,
                description=str(doc.get("description") or "").strip(),
                template=str(doc.get("template") or ""),
                arguments=[a for a in (doc.get("arguments") or []) if isinstance(a, dict)],
            )
        elif kind == "resource":
            name = str(doc.get("name") or "").strip()
            uri = str(doc.get("uri") or "").strip()
            if not name or not uri:
                raise RegistryError(f"resource missing name/uri in {doc.get('_file')}")
            reg.resources[uri] = ResourceSpec(
                name=name,
                uri=uri,
                description=str(doc.get("description") or "").strip(),
                path=str(doc.get("path") or "").strip(),
                impl=str(doc.get("impl") or "").strip(),
                mimeType=str(doc.get("mimeType") or "text/plain").strip(),
                maxBytes=int(doc.get("maxBytes") or 65536),
            )

    _validate(reg)
    _CACHE["registry"] = reg
    _CACHE["signature"] = signature
    return reg


def _validate(reg: Registry) -> None:
    if "default" not in reg.profiles:
        raise RegistryError("registry requires a 'default' profile")
    for prof_name, prof in reg.profiles.items():
        for group in prof.get("groups") or []:
            if group not in reg.groups:
                raise RegistryError(f"profile {prof_name!r} references unknown group {group!r}")
        for tool_name in prof.get("tools") or []:
            if tool_name not in reg.tools:
                raise RegistryError(f"profile {prof_name!r} references unknown tool {tool_name!r}")
    for group_name, group in reg.groups.items():
        for tool_name in group.get("tools") or []:
            if tool_name not in reg.tools:
                raise RegistryError(f"group {group_name!r} references unknown tool {tool_name!r}")
    for tool in reg.tools.values():
        if tool.group not in reg.groups:
            raise RegistryError(f"tool {tool.name!r} references unknown group {tool.group!r}")


def validate_handlers(reg: Registry, handler_names: set[str], *, extra_allowed: set[str] | None = None) -> None:
    """Ensure every declared native tool has an implementation handler."""
    allowed = set(handler_names) | set(extra_allowed or set())
    missing = sorted(t.name for t in reg.tools.values() if t.type == "native" and t.name not in allowed)
    if missing and not reg.ignore_unknown_tools:
        raise RegistryError(f"registry tools have no handler: {missing}")


def write_tool_docs(path: Path | None = None) -> Path:
    root = Path(__file__).resolve().parents[3]
    target = Path(path or root / "docs" / "reference" / "mcp-tools.md")
    target.parent.mkdir(parents=True, exist_ok=True)
    reg = load_registry(force=True)
    target.write_text(reg.render_markdown(), encoding="utf-8")
    return target
