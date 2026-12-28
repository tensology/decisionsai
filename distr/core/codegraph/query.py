"""Query layer for the shared code graph: explore, node, blast_radius."""

from __future__ import annotations

import json
import re
from collections import deque
from pathlib import Path
from typing import Any

from .dispatch import dynamic_summary, unresolved_calls_for
from .store import GraphStore, _now_iso, workspace_key
from .subprojects import discover_subprojects, resolve_workspace

_STOP = {
    "how", "does", "do", "work", "works", "working", "the", "a", "an", "of", "in", "to", "for",
    "and", "or", "on", "at", "by", "with", "from", "what", "where", "which", "who", "when", "why",
    "is", "are", "was", "be", "it", "this", "that", "find", "show", "me", "explain", "trace",
    "call", "calls", "calling", "path", "paths", "blast", "radius", "code", "function", "functions",
    "class", "classes", "method", "methods", "file", "files", "symbol", "symbols", "about", "into",
    "using", "use", "used", "between", "all", "list", "get", "set",
}
_CAMEL_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z])|[A-Z][a-z]+|[a-z]+|[0-9]+")
_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _tokens(query: str) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in _WORD_RE.findall(query or ""):
        candidates = [raw.lower()]
        candidates.extend(part.lower() for part in _CAMEL_RE.findall(raw))
        candidates.extend(part for part in raw.lower().split("_"))
        for token in candidates:
            token = token.strip()
            if len(token) < 2 or token in _STOP or token in seen:
                continue
            seen.add(token)
            out.append(token)
    return out[:16]


def _open_store(store: GraphStore | None) -> tuple[GraphStore, bool]:
    if store is not None:
        return store, False
    return GraphStore(), True


def _workspace_meta(st: GraphStore, ws: str) -> dict[str, Any]:
    meta = {row["key"]: row["value"] for row in st.conn.execute(
        "SELECT key, value FROM meta WHERE workspace=?", (ws,)).fetchall()}
    files = int(st.conn.execute("SELECT COUNT(*) FROM files WHERE workspace=?", (ws,)).fetchone()[0])
    return {
        "key": ws,
        "root": meta.get("root") or "",
        "index_hash": meta.get("index_hash") or "",
        "indexed_at": meta.get("indexed_at") or "",
        "files_indexed": files,
    }


def _rank_candidates(st: GraphStore, ws: str, tokens: list[str], *, limit: int = 40) -> list[dict[str, Any]]:
    scored: dict[int, dict[str, Any]] = {}

    def bump(row, points: float, matched: set[str]) -> None:
        sid = int(row["id"])
        entry = scored.setdefault(sid, {"row": row, "score": 0.0, "matched": set()})
        entry["score"] += points
        entry["matched"] |= matched

    for token in tokens:
        like_exact = token.lower()
        rows = st.conn.execute(
            "SELECT id, path, name, qualified_name, kind, start_line, end_line, signature, doc, rank"
            " FROM symbols WHERE workspace=? AND (lower(name)=? OR lower(name) LIKE ? OR"
            " lower(qualified_name) LIKE ?) LIMIT 80",
            (ws, like_exact, f"{like_exact}%", f"%{like_exact}%"),
        ).fetchall()
        for row in rows:
            name = str(row["name"] or "").lower()
            qname = str(row["qualified_name"] or "").lower()
            if name == like_exact:
                bump(row, 100.0, {token})
            elif name.startswith(like_exact):
                bump(row, 58.0, {token})
            elif like_exact in name:
                bump(row, 36.0, {token})
            elif like_exact in qname:
                bump(row, 22.0, {token})
        # file-path match → symbols in that file
        file_rows = st.conn.execute(
            "SELECT path FROM files WHERE workspace=? AND lower(path) LIKE ? LIMIT 5",
            (ws, f"%{like_exact}%"),
        ).fetchall()
        for frow in file_rows:
            path = str(frow["path"])
            for row in st.conn.execute(
                "SELECT id, path, name, qualified_name, kind, start_line, end_line, signature, doc, rank"
                " FROM symbols WHERE workspace=? AND path=? AND kind IN ('function','method','class') LIMIT 25",
                (ws, path),
            ).fetchall():
                bump(row, 14.0, {token})

    if tokens:
        fts_query = " OR ".join(f"{t}*" for t in tokens[:10])
        try:
            rows = st.conn.execute(
                "SELECT s.id, s.path, s.name, s.qualified_name, s.kind, s.start_line, s.end_line,"
                " s.signature, s.doc, s.rank FROM symbols_fts f JOIN symbols s"
                " ON s.id = f.symbol_id WHERE f.workspace=? AND symbols_fts MATCH ?"
                " ORDER BY bm25(symbols_fts) LIMIT 40",
                (ws, fts_query),
            ).fetchall()
            for row in rows:
                bump(row, 12.0, set(tokens))
        except Exception:
            pass

    kind_weight = {"function": 8.0, "method": 6.0, "class": 8.0, "interface": 2.0, "type": 1.0, "enum": 2.0}
    for entry in scored.values():
        row = entry["row"]
        entry["score"] += float(row["rank"] or 0.0) * 30.0
        entry["score"] += kind_weight.get(str(row["kind"]), 0.0)
        entry["score"] += len(entry["matched"]) * 12.0
    ordered = sorted(scored.values(), key=lambda e: e["score"], reverse=True)[:limit]
    return [
        {
            "id": int(e["row"]["id"]),
            "name": str(e["row"]["name"]),
            "qualified_name": str(e["row"]["qualified_name"]),
            "kind": str(e["row"]["kind"]),
            "path": str(e["row"]["path"]),
            "start_line": int(e["row"]["start_line"]),
            "end_line": int(e["row"]["end_line"]),
            "signature": str(e["row"]["signature"] or "")[:170],
            "doc": str(e["row"]["doc"] or "")[:80],
            "rank": round(float(e["row"]["rank"] or 0.0), 4),
            "score": round(float(e["score"]), 2),
            "matched": sorted(e["matched"])[:4],
        }
        for e in ordered
    ]


def _find_symbol(st: GraphStore, ws: str, symbol: str) -> list[dict[str, Any]]:
    needle = str(symbol or "").strip().lower()
    if not needle:
        return []
    rows = st.conn.execute(
        "SELECT id, path, name, qualified_name, kind, start_line, end_line, signature, doc, rank"
        " FROM symbols WHERE workspace=? AND (lower(qualified_name)=? OR lower(name)=?)"
        " ORDER BY rank DESC LIMIT 10",
        (ws, needle, needle),
    ).fetchall()
    if not rows:
        rows = st.conn.execute(
            "SELECT id, path, name, qualified_name, kind, start_line, end_line, signature, doc, rank"
            " FROM symbols WHERE workspace=? AND lower(qualified_name) LIKE ? ORDER BY rank DESC LIMIT 10",
            (ws, f"%{needle}%"),
        ).fetchall()
    out = []
    for row in rows:
        out.append({
            "id": int(row["id"]),
            "name": str(row["name"]),
            "qualified_name": str(row["qualified_name"]),
            "kind": str(row["kind"]),
            "path": str(row["path"]),
            "start_line": int(row["start_line"]),
            "end_line": int(row["end_line"]),
            "signature": str(row["signature"] or ""),
            "doc": str(row["doc"] or ""),
            "rank": round(float(row["rank"] or 0.0), 4),
        })
    out.sort(key=lambda s: (0 if s["qualified_name"].lower() == needle else 1,
                            0 if s["name"].lower() == needle else 1, -s["rank"]))
    return out


def _numbered_source(root: Path, symbols: list[dict[str, Any]], st: GraphStore, ws: str, *,
                     max_lines_per_symbol: int = 80) -> dict[str, Any]:
    """Verbatim line-numbered source grouped by file (capped per symbol)."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for sym in symbols:
        grouped.setdefault(sym["path"], []).append(sym)
    file_hashes = {
        str(row["path"]): str(row["sha256"])
        for row in st.conn.execute("SELECT path, sha256 FROM files WHERE workspace=?", (ws,)).fetchall()
    }
    files_out: list[dict[str, Any]] = []
    import hashlib

    for path in sorted(grouped):
        abs_path = root / path
        try:
            raw = abs_path.read_bytes()
        except OSError:
            files_out.append({"path": path, "missing": True, "symbols": [s["qualified_name"] for s in grouped[path]],
                              "source": ""})
            continue
        sha = hashlib.sha256(raw).hexdigest()
        lines = raw.decode("utf-8", errors="replace").splitlines()
        indexed_sha = file_hashes.get(path, "")
        spans: list[tuple[int, int]] = []
        for sym in sorted(grouped[path], key=lambda s: s["start_line"]):
            start = max(1, sym["start_line"])
            end = min(len(lines), sym["end_line"])
            if end - start >= max_lines_per_symbol:
                end = start + max_lines_per_symbol - 1
            span = (start, end)
            if spans and span[0] <= spans[-1][1] + 1:
                spans[-1] = (spans[-1][0], max(spans[-1][1], span[1]))
            else:
                spans.append(span)
        chunks: list[str] = []
        file_budget = 4200
        used = 0
        for start, end in spans:
            for number in range(start, end + 1):
                line = lines[number - 1]
                if len(line) > 170:
                    line = line[:167] + "…"
                chunk = f"{number}: {line}"
                used += len(chunk) + 1
                if used > file_budget:
                    chunks.append("… [source truncated; call decisions_node for a symbol]")
                    break
                chunks.append(chunk)
            if used > file_budget:
                break
            if end < min(len(lines), max(s["end_line"] for s in grouped[path])):
                chunks.append("…")
        files_out.append({
            "path": path,
            "lang": "",
            "sha256": sha,
            "stale": bool(indexed_sha) and sha != indexed_sha,
            "indexed_sha256": indexed_sha,
            "symbols": [s["qualified_name"] for s in grouped[path]],
            "source": "\n".join(chunks),
        })
    return {"files": files_out, "file_count": len(files_out)}


def _bfs_path(st: GraphStore, ws: str, src: int, dst: int, *, max_depth: int = 6, reverse: bool = False,
              max_visited: int = 350) -> list[int] | None:
    if src == dst:
        return [src]
    frontier: deque[tuple[int, list[int]]] = deque([(src, [src])])
    seen = {src}
    visited = 0
    while frontier and visited < max_visited:
        node, path = frontier.popleft()
        visited += 1
        if len(path) > max_depth:
            continue
        if reverse:
            rows = list(st.conn.execute(
                "SELECT src_symbol_id AS nxt, kind FROM edges WHERE workspace=? AND dst_symbol_id=?"
                " AND kind!='contains' LIMIT 30", (ws, node)).fetchall())
            rows.sort(key=lambda r: 0 if str(r["kind"]) == "call" else 1)
        else:
            rows = list(st.conn.execute(
                "SELECT dst_symbol_id AS nxt, kind FROM edges WHERE workspace=? AND src_symbol_id=?"
                " AND kind!='contains' AND dst_symbol_id IS NOT NULL LIMIT 30",
                (ws, node)).fetchall())
            rows.sort(key=lambda r: 0 if str(r["kind"]) == "call" else 1)
        for row in rows:
            nxt = int(row["nxt"] or 0)
            if not nxt or nxt in seen:
                continue
            new_path = path + [nxt]
            if nxt == dst:
                return new_path
            seen.add(nxt)
            frontier.append((nxt, new_path))
    return None


def _symbol_names(st: GraphStore, ws: str, ids: list[int]) -> dict[int, dict[str, Any]]:
    if not ids:
        return {}
    marks = ",".join("?" for _ in ids)
    rows = st.conn.execute(
        f"SELECT id, name, qualified_name, path, kind, start_line FROM symbols"
        f" WHERE workspace=? AND id IN ({marks})", [ws, *ids]).fetchall()
    return {int(r["id"]): dict(r) for r in rows}


def _blast_radius_data(st: GraphStore, ws: str, symbol: dict[str, Any], *, depth: int = 5) -> dict[str, Any]:
    sid = int(symbol["id"])
    seen: dict[int, int] = {}
    frontier: deque[tuple[int, int]] = deque([(sid, 0)])
    max_nodes = 1200
    while frontier and len(seen) < max_nodes:
        current, dist = frontier.popleft()
        if dist >= depth:
            continue
        rows = st.conn.execute(
            "SELECT src_symbol_id FROM edges WHERE workspace=? AND dst_symbol_id=? AND kind!='contains'"
            " AND src_symbol_id!=0 LIMIT 40", (ws, current)).fetchall()
        for row in rows:
            src = int(row["src_symbol_id"])
            if src and src not in seen and src != sid:
                seen[src] = dist + 1
                frontier.append((src, dist + 1))
    info = _symbol_names(st, ws, list(seen))
    by_file: dict[str, int] = {}
    top: list[dict[str, Any]] = []
    for src_id, dist in sorted(seen.items(), key=lambda kv: (kv[1], kv[0])):
        info_row = info.get(src_id)
        if not info_row:
            continue
        path = str(info_row["path"])
        by_file[path] = by_file.get(path, 0) + 1
        top.append({
            "qualified_name": str(info_row["qualified_name"]),
            "path": path,
            "start_line": int(info_row["start_line"]),
            "depth": dist,
        })
    # file-level importers
    importers = [
        str(row["path"]) for row in st.conn.execute(
            "SELECT DISTINCT path FROM imports WHERE workspace=? AND resolved_path=?",
            (ws, symbol["path"])).fetchall()
    ]
    dynamic = dynamic_summary(st, ws)
    return {
        "symbol": str(symbol["qualified_name"]),
        "total_dependents": len(seen) + len(importers),
        "symbol_dependents": len(seen),
        "file_importers": sorted(importers)[:10],
        "by_file": dict(sorted(by_file.items(), key=lambda kv: kv[1], reverse=True)[:8]),
        "top_dependents": top[:8],
        "dynamic_dispatch_files": len(dynamic["files"]),
        "unresolved_refs": unresolved_calls_for(st, ws, str(symbol["name"])),
    }


def explore(
    root: str | Path,
    query: str,
    *,
    limit: int = 8,
    project_path: str | Path | None = None,
    store: GraphStore | None = None,
) -> dict[str, Any]:
    """One-call answer: verbatim source + call paths + blast radius for a question."""
    base = resolve_workspace(project_path or root)
    ws = workspace_key(base)
    st, owned = _open_store(store)
    try:
        meta = _workspace_meta(st, ws)
        if not meta["files_indexed"]:
            return {"error": "workspace_not_indexed", "workspace": meta, "query": query,
                    "hint": "run index_workspace(root) or `python -m distr.core.codegraph.cli index`"}
        tokens = _tokens(query)
        candidates = _rank_candidates(st, ws, tokens, limit=max(limit, 8))
        resolved = candidates[: max(1, min(limit, 20))]

        call_paths: list[dict[str, Any]] = []
        if len(resolved) >= 2:
            top = resolved[:4]
            names = _symbol_names(st, ws, [s["id"] for s in top])
            pairs: list[tuple[int, int]] = [(0, 1), (0, 2), (1, 2), (0, 3)]
            for i, j in pairs:
                if j >= len(top) or i >= len(top):
                    continue
                src, dst = top[i], top[j]
                path_ids = _bfs_path(st, ws, src["id"], dst["id"])
                direction = "outgoing"
                if path_ids is None:
                    path_ids = _bfs_path(st, ws, src["id"], dst["id"], reverse=True)
                    direction = "incoming"
                if path_ids:
                    path_names = [names.get(pid, {}).get("qualified_name", "?") for pid in path_ids]
                    call_paths.append({
                        "from": src["qualified_name"], "to": dst["qualified_name"],
                        "direction": direction, "length": len(path_ids) - 1, "path": path_names,
                    })
                    if len(call_paths) >= 3:
                        break

        blast = _blast_radius_data(st, ws, resolved[0]) if resolved else {}
        # Source is only returned for the primary symbols (keeps the payload small); the rest
        # keep their signature + line range so a second query can pull them if needed.
        if resolved:
            primary_file = resolved[0]["path"]
            source_symbols = [resolved[0]]
            source_symbols += [s for s in resolved[1:4] if s["path"] == primary_file][:2]
        else:
            source_symbols = []
        src_block = _numbered_source(base, source_symbols, st, ws, max_lines_per_symbol=45) if source_symbols else {"files": [], "file_count": 0}

        if resolved:
            top_score = resolved[0]["score"]
            exact = any(t == resolved[0]["name"].lower() for t in tokens)
            confidence = "high" if (exact or top_score >= 90) else "medium" if top_score >= 30 else "low"
        else:
            confidence = "low"

        subprojects = discover_subprojects(base)
        payload: dict[str, Any] = {
            "workspace": {
                **meta,
                "subprojects": [s["relative"] for s in subprojects],
            },
            "query": query,
            "tokens": tokens,
            "resolved": resolved,
            "call_paths": call_paths,
            "blast_radius": blast,
            "source": src_block["files"],
            "source_for": [s["qualified_name"] for s in source_symbols],
            "confidence": confidence,
            "note": "returned source is verbatim and line-numbered for the primary symbols; treat it as already read",
            "generated_at": _now_iso(),
        }
        payload["tokens_estimate"] = max(1, len(json.dumps(payload, default=str).encode("utf-8")) // 4)
        return payload
    finally:
        if owned:
            st.close()


def node(
    root: str | Path,
    symbol: str,
    *,
    project_path: str | Path | None = None,
    store: GraphStore | None = None,
) -> dict[str, Any]:
    base = resolve_workspace(project_path or root)
    ws = workspace_key(base)
    st, owned = _open_store(store)
    try:
        meta = _workspace_meta(st, ws)
        if not meta["files_indexed"]:
            return {"error": "workspace_not_indexed", "workspace": meta}
        matches = _find_symbol(st, ws, symbol)
        if not matches:
            return {"error": "symbol_not_found", "symbol": symbol, "workspace": meta}
        primary = matches[0]
        callers = [
            dict(row) for row in st.conn.execute(
                "SELECT s.qualified_name, s.name, s.kind, s.path, s.start_line, e.line, e.kind AS edge_kind"
                " FROM edges e JOIN symbols s ON s.id=e.src_symbol_id WHERE e.workspace=?"
                " AND e.dst_symbol_id=? AND e.kind!='contains' ORDER BY e.kind, s.qualified_name LIMIT 60",
                (ws, primary["id"])).fetchall()
        ]
        callees = [
            dict(row) for row in st.conn.execute(
                "SELECT s.qualified_name, s.name, s.kind, s.path, s.start_line, e.line, e.kind AS edge_kind"
                " FROM edges e JOIN symbols s ON s.id=e.dst_symbol_id WHERE e.workspace=?"
                " AND e.src_symbol_id=? AND e.kind!='contains' ORDER BY e.kind, s.qualified_name LIMIT 80",
                (ws, primary["id"])).fetchall()
        ]
        src_block = _numbered_source(base, [primary], st, ws)
        return {
            "workspace": meta,
            "symbol": primary,
            "ambiguous": matches[1:] if len(matches) > 1 else [],
            "source": src_block["files"],
            "callers": callers,
            "callees": callees,
            "blast_radius": _blast_radius_data(st, ws, primary),
        }
    finally:
        if owned:
            st.close()


def blast_radius(
    root: str | Path,
    symbol: str,
    *,
    depth: int = 5,
    project_path: str | Path | None = None,
    store: GraphStore | None = None,
) -> dict[str, Any]:
    base = resolve_workspace(project_path or root)
    ws = workspace_key(base)
    st, owned = _open_store(store)
    try:
        meta = _workspace_meta(st, ws)
        if not meta["files_indexed"]:
            return {"error": "workspace_not_indexed", "workspace": meta}
        matches = _find_symbol(st, ws, symbol)
        if not matches:
            return {"error": "symbol_not_found", "symbol": symbol, "workspace": meta}
        primary = matches[0]
        data = _blast_radius_data(st, ws, primary, depth=depth)
        data["workspace"] = meta
        data["ambiguous"] = matches[1:] if len(matches) > 1 else []
        return data
    finally:
        if owned:
            st.close()


def project_impact(graph, subjects=(), *, paths=(), read_only=False):
    """Return an explicit degraded answer instead of treating unknown scope as safe."""
    import sqlite3
    import subprocess
    from .project_graph import degraded

    if graph is None:
        return degraded("project graph unavailable")
    try:
        return graph.impact(subjects, paths=paths, read_only=read_only)
    except (OSError, ValueError, KeyError, sqlite3.Error, subprocess.SubprocessError) as error:
        return degraded(str(error))
