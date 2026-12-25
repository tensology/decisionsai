#!/usr/bin/env python3
"""CLI for the DecisionsAI MCP tool surface.

Usage:
  python -m distr.core.mcp_server.cli list [--profile minimal] [--json]
  python -m distr.core.mcp_server.cli inspect [--json]
  python -m distr.core.mcp_server.cli prompts
  python -m distr.core.mcp_server.cli resources
  python -m distr.core.mcp_server.cli docs [--out PATH]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from distr.core.mcp_server.registry import (  # noqa: E402
    RegistryError,
    load_registry,
    validate_handlers,
    write_tool_docs,
)


def _checked():
    from distr.core.mcp_server.tools import NATIVE_TOOLS

    reg = load_registry(force=True)
    validate_handlers(reg, set(NATIVE_TOOLS))
    return reg


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="decisions mcp", description="DecisionsAI MCP tool surface CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="List exposed tools for a host profile")
    p_list.add_argument("--profile", default="default")
    p_list.add_argument("--json", dest="as_json", action="store_true")

    p_inspect = sub.add_parser("inspect", help="Inspect the whole registry (tools/groups/profiles/prompts/resources)")
    p_inspect.add_argument("--json", dest="as_json", action="store_true")

    sub.add_parser("prompts", help="List prompts")
    sub.add_parser("resources", help="List resources")

    p_docs = sub.add_parser("docs", help="Regenerate docs/reference/mcp-tools.md from the registry")
    p_docs.add_argument("--out", default="")

    args = parser.parse_args(argv)
    try:
        reg = _checked()
    except RegistryError as exc:
        print(f"registry error: {exc}", file=sys.stderr)
        return 2

    if args.command == "list":
        tools = reg.tools_for_profile(args.profile)
        if args.as_json:
            print(json.dumps([t.to_inspect() | {"description": t.description} for t in tools], indent=2))
        else:
            print(f"profile: {args.profile} ({len(tools)} tools)")
            for t in tools:
                print(f"  {t.name:34s} group={t.group:9s} readOnly={t.readOnly} maxBytes={t.maxBytes}  {t.description}")
        return 0
    if args.command == "inspect":
        data = reg.inspect()
        if args.as_json:
            print(json.dumps(data, indent=2))
        else:
            print(f"registry v{data['registryVersion']} · {len(data['tools'])} tools · "
                  f"{len(data['groups'])} groups · {len(data['profiles'])} profiles · "
                  f"{len(data['prompts'])} prompts · {len(data['resources'])} resources")
        return 0
    if args.command == "prompts":
        for name, p in sorted(reg.prompts.items()):
            print(f"{name:10s} {p.description}")
        return 0
    if args.command == "resources":
        for uri, r in sorted(reg.resources.items()):
            print(f"{uri:42s} {r.mimeType:18s} {r.description}")
        return 0
    if args.command == "docs":
        target = write_tool_docs(Path(args.out) if args.out else None)
        print(f"wrote {target}")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
