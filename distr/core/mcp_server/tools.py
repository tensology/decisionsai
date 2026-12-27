"""Tool surface for Decisions MCP server mode.

Read-mostly native tools + relayed vendor MCP tools (``vendor__<server>__<tool>``).
Hard denylist: speech injection / direct TTS can never be exposed or relayed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import Any, Callable

logger = logging.getLogger(__name__)

SERVER_NAME = "decisions"
VENDOR_PREFIX = "vendor__"
_DENY_RE = re.compile(r"(speak_text_directly|speech[_\-/]?inject|inject[_\-]?speech|/api/speech)", re.I)


def is_denied(name: str) -> bool:
    return bool(_DENY_RE.search(name or ""))


def _vendor_name(server: str, tool: str) -> str:
    seg = lambda s: re.sub(r"[^A-Za-z0-9_\-]", "_", s)[:64]  # noqa: E731
    return f"{VENDOR_PREFIX}{seg(server)}__{seg(tool)}"


# ---------------------------------------------------------------- native tools

def _version() -> str:
    try:
        from distr.core.paths import CORE_DIR
        from pathlib import Path

        p = Path(CORE_DIR) / "VERSION"
        return p.read_text(encoding="utf-8").strip() if p.exists() else ""
    except Exception:
        return ""


def _native_status(_args: dict, ctx: "RelayContext") -> dict:
    return {
        "server": SERVER_NAME,
        "version": _version(),
        "relay_vendors": ctx.relay,
        "vendor_servers_connected": ctx.connected_servers(),
    }


def _native_list_mcp_servers(_args: dict, ctx: "RelayContext") -> dict:
    """Names/transport/enabled/connected only — never commands, env or headers."""
    from distr.core.mcp.config import load_mcp_config

    doc = load_mcp_config()
    connected = set(ctx.connected_servers())
    return {
        "servers": [
            {"name": s.name, "enabled": s.enabled, "transport": s.transport,
             "connected": s.name in connected}
            for s in doc.servers
        ]
    }


def _native_list_agent_tools(_args: dict, _ctx: "RelayContext") -> dict:
    """Names of tools registered in the Decisions agent registry (names only)."""
    try:
        from distr.core.agent.tools.registry import get_tool_registry  # type: ignore

        reg = get_tool_registry()
        names = sorted({r.tool.name for r in reg.iter_records()})
    except Exception:
        names = []
    return {"tools": [n for n in names if not is_denied(n)]}


def _native_route_skills(args: dict, _ctx: "RelayContext") -> dict:
    """Route a task/ticket text to the top-N catalog skills (lazy skill loading)."""
    from distr.core.skills.router import route_skills

    query = str(args.get("query") or "").strip()
    try:
        limit = int(args.get("limit") or 3)
    except (TypeError, ValueError):
        limit = 3
    limit = max(1, min(limit, 8))
    hits = route_skills(query, limit=limit)
    return {"query": query, "skills": [h.to_dict() for h in hits]}


def _native_retrieve_instructions(args: dict, _ctx: "RelayContext") -> dict:
    """Return the short operating contract for a tool/skill group (or list groups)."""
    from distr.core.mcp_server.groups import group_names, instructions_for_group, list_groups

    group = str(args.get("group") or "").strip().lower()
    if not group:
        return {"groups": list_groups()}
    text = instructions_for_group(group)
    if text is None:
        return {"group": group, "error": f"unknown group {group!r}", "groups": group_names()}
    return {"group": group, "instructions": text}


def _native_fetch(args: dict, _ctx: "RelayContext") -> dict:
    """Return the full payload behind a truncation handle."""
    from distr.core.mcp_server.response import fetch_payload

    handle = str(args.get("handle") or "").strip()
    text = fetch_payload(handle)
    if text is None:
        return {"error": "unknown_handle", "handle": handle, "hint": "the handle expired or was never issued"}
    return {"handle": handle, "bytes": len(text.encode("utf-8")), "text": text}


def _codegraph_workspace(args: dict) -> str:
    import os

    return str(args.get("project_path") or os.environ.get("DECISIONS_PROJECT_DIR") or os.getcwd())


def _native_explore(args: dict, _ctx: "RelayContext") -> dict:
    from distr.core.codegraph.query import explore

    query = str(args.get("query") or "").strip()
    if not query:
        return {"error": "query_required", "hint": "pass a natural-language question or symbol names"}
    try:
        limit = int(args.get("limit") or 8)
    except (TypeError, ValueError):
        limit = 8
    return explore(_codegraph_workspace(args), query, limit=max(1, min(limit, 20)),
                   project_path=args.get("project_path") or None)


def _native_node(args: dict, _ctx: "RelayContext") -> dict:
    from distr.core.codegraph.query import node

    symbol = str(args.get("symbol") or "").strip()
    if not symbol:
        return {"error": "symbol_required"}
    return node(_codegraph_workspace(args), symbol, project_path=args.get("project_path") or None)


def _native_blast_radius(args: dict, _ctx: "RelayContext") -> dict:
    from distr.core.codegraph.query import blast_radius

    symbol = str(args.get("symbol") or "").strip()
    if not symbol:
        return {"error": "symbol_required"}
    try:
        depth = int(args.get("depth") or 5)
    except (TypeError, ValueError):
        depth = 5
    return blast_radius(_codegraph_workspace(args), symbol, depth=max(1, min(depth, 8)),
                        project_path=args.get("project_path") or None)


def _native_policy_check(args: dict, _ctx: "RelayContext") -> dict:
    """Evaluate the tiered policy for a tool call (used by external harnesses without hooks)."""
    from distr.core.trust.policy_engine import authorize_tool_action

    tool = str(args.get("tool") or "").strip()
    if not tool:
        return {"error": "tool_required"}
    call_args = args.get("args") if isinstance(args.get("args"), dict) else {}
    mode = str(args.get("mode") or "default")
    interactive = args.get("interactive")
    result = authorize_tool_action(tool, call_args, mode=mode,
                                   interactive=(bool(interactive) if interactive is not None else None))
    return {
        "tool": tool,
        "mode": result["mode"],
        "decision": result["decision"],
        "allowed": result["allowed"],
        "reasons": result["reasons"],
        "matched_rule": (result.get("matched_rule") or {}).get("name"),
        "tier": result.get("tier"),
        "checker_hits": [h["name"] for h in result.get("checker_hits") or []],
        "policy_digest": result.get("policy_digest"),
        "hint": "deny = do not run; ask_user = request explicit approval; allow = proceed",
    }


def _native_harness_improve(args: dict, ctx: "RelayContext") -> dict:
    from distr.core.harness.action import run_harness_action

    try:
        summary = run_harness_action({
            "task_id": args.get("task_id") or "noisy-code-review",
            "mode": args.get("mode") or "parallel",
            "k": int(args.get("k") or 1),
            "workers": int(args.get("workers") or 2),
            "root": args.get("root") or "",
        })
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": type(exc).__name__, "message": str(exc)[:400]}
    return {
        "ok": summary.get("ok"), "task_id": summary.get("task_id"),
        "domain": summary.get("domain"), "mode": summary.get("mode"), "k": summary.get("k"),
        "score_before": summary.get("score_before"), "score_after": summary.get("score_after"),
        "chosen_edits": summary.get("chosen_edits"), "ledger": summary.get("ledger"),
        "usd": summary.get("usd"), "proposer": summary.get("proposer"),
        "proposer_calls": [{k: v for k, v in c.items() if k != "edits"} for c in
                           (summary.get("proposer_calls") or [])],
        "library": summary.get("library"),
    }


NATIVE_TOOLS: dict[str, tuple[str, dict, Callable[[dict, "RelayContext"], dict]]] = {
    "decisions_status": ("Decisions server status and connected vendor MCP servers.",
                         {"type": "object", "properties": {}}, _native_status),
    "decisions_list_mcp_servers": ("List configured vendor MCP servers (no secrets).",
                                   {"type": "object", "properties": {}}, _native_list_mcp_servers),
    "decisions_list_agent_tools": ("List tool names registered in the Decisions agent (read-only).",
                                   {"type": "object", "properties": {}}, _native_list_agent_tools),
    "decisions_route_skills": (
        "Route a task or ticket text to the best catalog skills (returns top-N ids + why).",
        {"type": "object", "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}},
         "required": ["query"]},
        _native_route_skills,
    ),
    "decisions_retrieve_instructions": (
        "Return the short operating contract for a tool/skill group; omit group to list groups.",
        {"type": "object", "properties": {"group": {"type": "string"}}},
        _native_retrieve_instructions,
    ),
    "decisions_fetch": (
        "Fetch the full payload behind a truncation handle returned by any tool.",
        {"type": "object", "properties": {"handle": {"type": "string"}}, "required": ["handle"]},
        _native_fetch,
    ),
    "decisions_explore": (
        "Answer a question about the codebase from the shared code graph in one call: "
        "verbatim line-numbered source for primary symbols, call paths, and blast radius.",
        {"type": "object", "properties": {"query": {"type": "string"}, "limit": {"type": "integer"},
                                          "project_path": {"type": "string"}},
         "required": ["query"]},
        _native_explore,
    ),
    "decisions_node": (
        "Show one symbol with its file source, callers, callees and blast radius.",
        {"type": "object", "properties": {"symbol": {"type": "string"}, "project_path": {"type": "string"}},
         "required": ["symbol"]},
        _native_node,
    ),
    "decisions_policy_check": (
        "Evaluate the tiered tool policy for a tool call (allow / ask_user / deny + reasons).",
        {"type": "object", "properties": {"tool": {"type": "string"}, "args": {"type": "object"},
                                          "mode": {"type": "string"}, "interactive": {"type": "boolean"}},
         "required": ["tool"]},
        _native_policy_check,
    ),
    "decisions_harness_improve": (
        "Run model-backed harness recursion for a task (propose-probe-compose), record the adopted "
        "lesson in the per-domain library, and return scores/ledger/cost/receipts.",
        {"type": "object", "properties": {"task_id": {"type": "string"}, "mode": {"type": "string"},
                                          "k": {"type": "integer"}, "workers": {"type": "integer"},
                                          "root": {"type": "string"}}},
        lambda args, ctx: _native_harness_improve(args, ctx),
    ),
    "decisions_blast_radius": (
        "Transitive dependents of a symbol from the shared code graph, grouped by file.",
        {"type": "object", "properties": {"symbol": {"type": "string"}, "depth": {"type": "integer"},
                                          "project_path": {"type": "string"}},
         "required": ["symbol"]},
        _native_blast_radius,
    ),
    "decisions_media_status": (
        "Check configured image, video, music, SFX, and voiceover providers (no secrets).",
        {"type": "object", "properties": {}},
        lambda _args, _ctx: _native_media_status(),
    ),
    "decisions_image_generate": (
        "Generate an image asset for a project using the configured Image provider.",
        {"type": "object", "properties": {"prompt": {"type": "string"}, "filename": {"type": "string"},
                                          "style": {"type": "string"}, "project_folder": {"type": "string"}},
         "required": ["prompt"]},
        lambda args, _ctx: _native_dev_media("image_generate", args),
    ),
    "decisions_video_generate": (
        "Generate a video clip using the configured video provider.",
        {"type": "object", "properties": {"prompt": {"type": "string"}, "start_image": {"type": "string"},
                                          "end_image": {"type": "string"}, "duration": {"type": "integer"},
                                          "filename": {"type": "string"}, "project_folder": {"type": "string"}},
         "required": ["prompt"]},
        lambda args, _ctx: _native_dev_media("video_generate", args),
    ),
    "decisions_sound_generate": (
        "Generate music tracks or sound effects (SFX/foley/UI audio).",
        {"type": "object", "properties": {"prompt": {"type": "string"}, "kind": {"type": "string"},
                                          "duration_sec": {"type": "number"}, "instrumental": {"type": "boolean"},
                                          "style": {"type": "string"}, "provider": {"type": "string"},
                                          "model": {"type": "string"}, "filename": {"type": "string"},
                                          "output_dir": {"type": "string"}, "allow_fallback": {"type": "boolean"},
                                          "project_folder": {"type": "string"}},
         "required": ["prompt"]},
        lambda args, _ctx: _native_dev_media("sound_generate", args),
    ),
    "decisions_voiceover_generate": (
        "Generate spoken voiceover audio.",
        {"type": "object", "properties": {"text": {"type": "string"}, "voice": {"type": "string"},
                                          "language": {"type": "string"}, "provider": {"type": "string"},
                                          "model": {"type": "string"}, "filename": {"type": "string"},
                                          "output_dir": {"type": "string"}, "allow_fallback": {"type": "boolean"},
                                          "project_folder": {"type": "string"}},
         "required": ["text"]},
        lambda args, _ctx: _native_dev_media("voiceover_generate", args),
    ),
}


def _native_media_status() -> dict[str, Any]:
    from distr.core.media.sound_providers import list_sound_models
    from distr.core.workflow.dev_agent_tools import tools_status

    return {
        "dev_tools": tools_status(),
        "sound_models": list_sound_models(),
    }


def _native_dev_media(tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
    from distr.core.workflow.dev_agent_tools import call_tool

    clean = dict(args or {})
    project_folder = clean.pop("project_folder", None)
    return call_tool(tool_name, clean, project_folder=project_folder)


# ---------------------------------------------------------------- registry

def checked_registry():
    """Load+validate the YAML registry; returns None when the kill switch is off."""
    from distr.core.mcp_server import registry as registry_mod

    if not registry_mod.registry_enabled():
        return None
    reg = registry_mod.load_registry()
    registry_mod.validate_handlers(reg, set(NATIVE_TOOLS))
    return reg


def _spec_for(name: str):
    try:
        reg = checked_registry()
    except Exception:
        logger.warning("MCP registry invalid; falling back to legacy tool table", exc_info=True)
        return None
    if reg is None:
        return None
    return reg.tools.get(name)


# ---------------------------------------------------------------- vendor relay

class RelayContext:
    """Wraps the process MCP hub. ``hub_factory`` lets stdio mode own a hub."""

    def __init__(self, relay: bool, hub_getter: Callable[[], Any] | None = None) -> None:
        self.relay = relay
        self._hub_getter = hub_getter or _default_hub

    def hub(self):
        if not self.relay:
            return None
        try:
            return self._hub_getter()
        except Exception:
            logger.debug("MCP hub unavailable", exc_info=True)
            return None

    def connected_servers(self) -> list[str]:
        hub = self.hub()
        if hub is None:
            return []
        try:
            return sorted(hub.enabled_connected_servers())
        except Exception:
            return []

    def vendor_tools(self) -> dict[str, tuple[str, str, dict]]:
        out: dict[str, tuple[str, str, dict]] = {}
        hub = self.hub()
        if hub is None:
            return out
        for server in self.connected_servers():
            if server == SERVER_NAME or is_denied(server):
                continue
            try:
                specs = hub.list_tools(server)
            except Exception:
                logger.warning("relay list_tools failed for %r", server, exc_info=True)
                continue
            for spec in specs or []:
                tn = spec.get("name") if isinstance(spec, dict) else None
                if not isinstance(tn, str) or not tn.strip() or is_denied(tn):
                    continue
                out[_vendor_name(server, tn)] = (server, tn, spec)
        return out


def _default_hub():
    from distr.core.mcp.runtime import get_mcp_hub

    return get_mcp_hub()  # never spawns: only relays if the app already started the hub


def list_exposed_tools(ctx: RelayContext, profile: str | None = None) -> list[dict]:
    reg = None
    try:
        reg = checked_registry()
    except Exception:
        logger.warning("MCP registry invalid; legacy tool table will be used", exc_info=True)
    if reg is not None:
        tools = [spec.to_public() for spec in reg.tools_for_profile(profile or getattr(ctx, "profile", None))]
    else:
        tools = [
            {"name": n, "description": d, "inputSchema": s}
            for n, (d, s, _f) in NATIVE_TOOLS.items()
        ]
    for name, (server, tn, spec) in sorted(ctx.vendor_tools().items()):
        desc = spec.get("description") if isinstance(spec.get("description"), str) else ""
        schema = spec.get("inputSchema") if isinstance(spec.get("inputSchema"), dict) else {"type": "object"}
        tools.append({"name": name,
                      "description": f"[relayed from {server}] {desc or tn}"[:8000],
                      "inputSchema": schema})
    return [t for t in tools if not is_denied(t["name"])]


def _run_middleware(name: str, args: dict, schema: dict | None, read_only: bool, max_bytes: int,
                    max_rows: int, invoke: Callable[[], dict]) -> dict:
    from distr.core.agent.middleware import CallContext, chain_enabled, run_chain

    if not chain_enabled():
        result = invoke()
        return {"text": str(result.get("text") or ""), "is_error": bool(result.get("is_error"))}
    call_ctx = CallContext(
        tool=name,
        args=args,
        schema=schema,
        read_only=read_only,
        max_bytes=max_bytes,
        max_rows=max_rows,
    )
    result = run_chain(call_ctx, lambda _c: invoke())
    return {"text": str(result.get("text") or ""), "is_error": bool(result.get("is_error"))}


def call_exposed_tool(ctx: RelayContext, name: str, arguments: dict | None) -> dict:
    """Returns ``{"text": str, "is_error": bool}``. Every call runs the middleware chain."""
    args = arguments or {}
    if is_denied(name):
        return {"text": f"Tool {name!r} is not available", "is_error": True}
    if name in NATIVE_TOOLS:
        spec = _spec_for(name)
        schema = spec.params if spec is not None else NATIVE_TOOLS[name][1]
        max_bytes = spec.maxBytes if spec is not None else 8192
        max_rows = spec.maxRows if spec is not None else 100
        read_only = bool(spec.readOnly) if spec is not None else True
        handler = NATIVE_TOOLS[name][2]

        def _invoke() -> dict:
            return {"text": json.dumps(handler(args, ctx), default=str), "is_error": False}

        return _run_middleware(name, args, schema, read_only, max_bytes, max_rows, _invoke)
    if name.startswith(VENDOR_PREFIX):
        target = ctx.vendor_tools().get(name)
        hub = ctx.hub()
        if target is None or hub is None:
            return {"text": f"Unknown or disconnected vendor tool {name!r}", "is_error": True}
        server, tn, spec = target
        read_only = bool((spec or {}).get("annotations", {}).get("readOnlyHint", False)) if isinstance(spec, dict) else False

        def _invoke_vendor() -> dict:
            raw = hub.call_tool(server, tn, args)
            parts = []
            for item in (raw or {}).get("content") or []:
                if isinstance(item, dict) and item.get("type") == "text":
                    parts.append(str(item.get("text") or ""))
            text = "\n".join(parts) if parts else json.dumps(raw, default=str)
            return {"text": text, "is_error": bool((raw or {}).get("isError"))}

        return _run_middleware(name, args, None, read_only, 8192, 100, _invoke_vendor)
    return {"text": f"Unknown tool {name!r}", "is_error": True}


def build_server(ctx: RelayContext, profile: str | None = None):
    """Low-level ``mcp`` SDK server with dynamic tools, prompts and resources."""
    from mcp import types
    from mcp.server.lowlevel import Server

    server = Server(SERVER_NAME)
    reg = None
    try:
        reg = checked_registry()
    except Exception:
        logger.warning("MCP registry invalid; legacy tool/prompt surface will be used", exc_info=True)

    @server.list_tools()
    async def _list_tools() -> list[types.Tool]:
        specs = await asyncio.to_thread(list_exposed_tools, ctx, profile)
        return [types.Tool(name=s["name"], description=s["description"],
                           inputSchema=s["inputSchema"]) for s in specs]

    @server.call_tool()
    async def _call_tool(name: str, arguments: dict[str, Any] | None):
        res = await asyncio.to_thread(call_exposed_tool, ctx, name, arguments)
        if res["is_error"]:
            raise ValueError(res["text"])
        return [types.TextContent(type="text", text=res["text"])]

    if reg is not None and reg.prompts:
        from distr.core.mcp_server.prompts_resources import list_prompt_specs, render_prompt

        @server.list_prompts()
        async def _list_prompts() -> list[types.Prompt]:
            out = []
            for spec in list_prompt_specs(reg):
                out.append(types.Prompt(
                    name=spec["name"],
                    description=spec["description"],
                    arguments=[types.PromptArgument(name=a["name"], description=a["description"],
                                                    required=a["required"]) for a in spec["arguments"]],
                ))
            return out

        @server.get_prompt()
        async def _get_prompt(name: str, arguments: dict[str, str] | None):
            rendered = render_prompt(reg, name, arguments)
            return types.GetPromptResult(
                description=rendered["description"],
                messages=[
                    types.PromptMessage(role="user", content=types.TextContent(type="text", text=m["text"]))
                    for m in rendered["messages"]
                ],
            )

    if reg is not None and reg.resources:
        from mcp.server.lowlevel.helper_types import ReadResourceContents

        from distr.core.mcp_server.prompts_resources import list_resource_specs, read_resource

        @server.list_resources()
        async def _list_resources() -> list[types.Resource]:
            return [
                types.Resource(name=r["name"], uri=r["uri"], description=r["description"], mimeType=r["mimeType"])
                for r in list_resource_specs(reg)
            ]

        @server.read_resource()
        async def _read_resource(uri):
            payload = read_resource(reg, str(uri))
            return [ReadResourceContents(content=payload["text"], mime_type=payload["mimeType"])]

    return server
