#!/usr/bin/env python3
"""CLI for the DecisionsAI shared code graph.

Usage:
  python -m distr.core.codegraph.cli index [--root PATH] [--full] [--json]
  python -m distr.core.codegraph.cli explore "how does X work" [--root PATH] [--limit 8] [--json]
  python -m distr.core.codegraph.cli node <symbol> [--root PATH] [--json]
  python -m distr.core.codegraph.cli blast-radius <symbol> [--root PATH] [--json]
  python -m distr.core.codegraph.cli stats [--root PATH] [--json]
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from distr.core.codegraph.indexer import index_workspace, workspace_stats  # noqa: E402
from distr.core.codegraph.query import blast_radius, explore, node  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="decisions graph", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p_index = sub.add_parser("index", help="Index (or incrementally refresh) a workspace")
    p_index.add_argument("--root", default=".")
    p_index.add_argument("--full", action="store_true")
    p_index.add_argument("--json", dest="as_json", action="store_true")

    p_explore = sub.add_parser("explore", help="Answer a question with source + call paths + blast radius")
    p_explore.add_argument("query")
    p_explore.add_argument("--root", default=".")
    p_explore.add_argument("--project", default="")
    p_explore.add_argument("--limit", type=int, default=8)
    p_explore.add_argument("--json", dest="as_json", action="store_true")

    p_node = sub.add_parser("node", help="Show one symbol with callers/callees/source")
    p_node.add_argument("symbol")
    p_node.add_argument("--root", default=".")
    p_node.add_argument("--json", dest="as_json", action="store_true")

    p_blast = sub.add_parser("blast-radius", help="Transitive dependents of a symbol")
    p_blast.add_argument("symbol")
    p_blast.add_argument("--root", default=".")
    p_blast.add_argument("--depth", type=int, default=5)
    p_blast.add_argument("--json", dest="as_json", action="store_true")

    p_stats = sub.add_parser("stats", help="Workspace index stats")
    p_stats.add_argument("--root", default=".")
    p_stats.add_argument("--json", dest="as_json", action="store_true")

    args = parser.parse_args(argv)

    if args.command == "index":
        result = index_workspace(args.root, full=args.full)
        if args.as_json:
            print(json.dumps(result, indent=None if False else 2))
        else:
            print(f"indexed {result['root']} [{result['workspace']}] hash={result['index_hash'][:12]} "
                  f"files={result['files_total']} symbols={result['symbols_total']} edges={result['edges_total']} "
                  f"indexed={result['files_indexed']} unchanged={result['files_unchanged']} "
                  f"removed={result['files_removed']} in {result['duration_ms']}ms")
        return 0
    if args.command == "explore":
        result = explore(args.root, args.query, limit=args.limit, project_path=args.project or None)
        if args.as_json:
            print(json.dumps(result, indent=2, default=str))
        else:
            print(f"workspace: {result.get('workspace', {}).get('root')} "
                  f"hash={str(result.get('workspace', {}).get('index_hash') or '')[:12]} "
                  f"confidence={result.get('confidence')}")
            for sym in result.get("resolved") or []:
                print(f"  - {sym['qualified_name']} [{sym['kind']}] {sym['path']}:{sym['start_line']} "
                      f"(score {sym['score']}, rank {sym['rank']})")
            for path in result.get("call_paths") or []:
                print(f"  path ({path['direction']}): {' -> '.join(path['path'])}")
            blast = result.get("blast_radius") or {}
            if blast:
                print(f"  blast radius: {blast.get('total_dependents', 0)} dependents "
                      f"({blast.get('symbol_dependents', 0)} symbols, {len(blast.get('file_importers') or [])} importers)")
        return 0
    if args.command == "node":
        result = node(args.root, args.symbol)
        print(json.dumps(result, indent=None if args.as_json else 2, default=str))
        return 0 if "error" not in result else 1
    if args.command == "blast-radius":
        result = blast_radius(args.root, args.symbol, depth=args.depth)
        print(json.dumps(result, indent=None if args.as_json else 2, default=str))
        return 0 if "error" not in result else 1
    if args.command == "stats":
        result = workspace_stats(args.root)
        print(json.dumps(result, indent=None if args.as_json else 2))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
