"""SQLite storage, FTS index, edge resolution and PageRank for the code graph."""

from __future__ import annotations

import hashlib
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .extract import FileFacts

SCHEMA_VERSION = 1


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def workspace_key(root: str | Path) -> str:
    resolved = str(Path(root).expanduser().resolve())
    return hashlib.sha1(resolved.encode("utf-8")).hexdigest()[:12]


def db_path() -> Path:
    explicit = (os.environ.get("DECISIONS_CODEGRAPH_DB") or "").strip()
    if explicit:
        return Path(explicit)
    try:
        from distr.core.paths import DB_DIR

        base = Path(DB_DIR)
    except Exception:
        base = Path(os.path.expanduser("~/.decisions")) / "db"
    return base / "codegraph" / "graph.sqlite"


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (workspace TEXT, key TEXT, value TEXT, PRIMARY KEY (workspace, key));
CREATE TABLE IF NOT EXISTS files (
  workspace TEXT, path TEXT, lang TEXT, sha256 TEXT, mtime_ns INTEGER, size INTEGER,
  lines INTEGER, indexed_at TEXT, PRIMARY KEY (workspace, path));
CREATE TABLE IF NOT EXISTS symbols (
  id INTEGER PRIMARY KEY AUTOINCREMENT, workspace TEXT, path TEXT, name TEXT,
  qualified_name TEXT, kind TEXT, start_line INTEGER, end_line INTEGER,
  signature TEXT, doc TEXT, parent TEXT, rank REAL DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_symbols_ws_name ON symbols(workspace, name);
CREATE INDEX IF NOT EXISTS idx_symbols_ws_path ON symbols(workspace, path);
CREATE TABLE IF NOT EXISTS imports (
  id INTEGER PRIMARY KEY AUTOINCREMENT, workspace TEXT, path TEXT, module TEXT,
  names TEXT, resolved_path TEXT, line INTEGER);
CREATE INDEX IF NOT EXISTS idx_imports_ws_path ON imports(workspace, path);
CREATE TABLE IF NOT EXISTS calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT, workspace TEXT, path TEXT, from_symbol_id INTEGER,
  from_q TEXT, name TEXT, line INTEGER, kind TEXT);
CREATE INDEX IF NOT EXISTS idx_calls_ws_path ON calls(workspace, path);
CREATE INDEX IF NOT EXISTS idx_calls_ws_name ON calls(workspace, name);
CREATE TABLE IF NOT EXISTS edges (
  id INTEGER PRIMARY KEY AUTOINCREMENT, workspace TEXT, src_symbol_id INTEGER,
  dst_symbol_id INTEGER, dst_name TEXT, kind TEXT, path TEXT, line INTEGER,
  dynamic INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS idx_edges_ws_src ON edges(workspace, src_symbol_id);
CREATE INDEX IF NOT EXISTS idx_edges_ws_src_kind ON edges(workspace, src_symbol_id, kind);
CREATE INDEX IF NOT EXISTS idx_edges_ws_dst ON edges(workspace, dst_symbol_id);
CREATE INDEX IF NOT EXISTS idx_edges_ws_dstname ON edges(workspace, dst_name);
CREATE INDEX IF NOT EXISTS idx_edges_ws_path ON edges(workspace, path);
CREATE TABLE IF NOT EXISTS strings (
  id INTEGER PRIMARY KEY AUTOINCREMENT, workspace TEXT, path TEXT, value TEXT, line INTEGER);
CREATE INDEX IF NOT EXISTS idx_strings_ws_path ON strings(workspace, path);
CREATE VIRTUAL TABLE IF NOT EXISTS symbols_fts USING fts5(
  workspace UNINDEXED, symbol_id UNINDEXED, name, qualified_name, kind, doc, signature,
  tokenize='unicode61');
"""


class GraphStore:
    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        row = self.conn.execute("SELECT value FROM meta WHERE workspace='*' AND key='schema_version'").fetchone()
        if row is None:
            self.conn.execute("INSERT OR REPLACE INTO meta (workspace, key, value) VALUES ('*','schema_version',?)",
                              (str(SCHEMA_VERSION),))
        self.conn.commit()

    def close(self) -> None:
        try:
            self.conn.close()
        except Exception:
            pass

    def __enter__(self) -> "GraphStore":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    # ---------------------------------------------------------- meta helpers

    def get_meta(self, ws: str, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM meta WHERE workspace=? AND key=?", (ws, key)).fetchone()
        return str(row["value"]) if row else default

    def set_meta(self, ws: str, key: str, value: str) -> None:
        self.conn.execute("INSERT OR REPLACE INTO meta (workspace, key, value) VALUES (?,?,?)", (ws, key, value))

    # ---------------------------------------------------------- writes

    def existing_files(self, ws: str) -> dict[str, dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT path, sha256, mtime_ns, size FROM files WHERE workspace=?", (ws,)
        ).fetchall()
        return {row["path"]: {"sha256": row["sha256"], "mtime_ns": row["mtime_ns"], "size": row["size"]} for row in rows}

    def delete_paths(self, ws: str, paths: Iterable[str]) -> None:
        paths = [str(p) for p in paths]
        for chunk_start in range(0, len(paths), 400):
            chunk = paths[chunk_start:chunk_start + 400]
            marks = ",".join("?" for _ in chunk)
            self._delete_symbols_for(ws, chunk, marks)
            for table in ("files", "imports", "calls", "edges", "strings"):
                self.conn.execute(f"DELETE FROM {table} WHERE workspace=? AND path IN ({marks})", [ws, *chunk])
        self.conn.commit()

    def _delete_symbols_for(self, ws: str, chunk: list[str], marks: str) -> None:
        ids = [
            row["id"]
            for row in self.conn.execute(
                f"SELECT id FROM symbols WHERE workspace=? AND path IN ({marks})", [ws, *chunk]
            ).fetchall()
        ]
        if ids:
            try:
                self.conn.executemany("DELETE FROM symbols_fts WHERE workspace=? AND symbol_id=?", [(ws, i) for i in ids])
            except sqlite3.OperationalError:
                pass
        self.conn.execute(f"DELETE FROM symbols WHERE workspace=? AND path IN ({marks})", [ws, *chunk])

    def wipe_workspace(self, ws: str) -> None:
        for table in ("files", "symbols", "imports", "calls", "edges", "strings", "meta"):
            self.conn.execute(f"DELETE FROM {table} WHERE workspace=?", (ws,))
        try:
            self.conn.execute("DELETE FROM symbols_fts WHERE workspace=?", (ws,))
        except sqlite3.OperationalError:
            pass
        self.conn.commit()

    def write_file_facts(self, ws: str, facts: FileFacts, stat: tuple[int, int]) -> list[int]:
        """Insert one file's facts. Returns inserted symbol row ids."""
        now = _now_iso()
        self.conn.execute(
            "INSERT OR REPLACE INTO files (workspace, path, lang, sha256, mtime_ns, size, lines, indexed_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (ws, facts.path, facts.lang, facts.sha256, int(stat[0]), int(stat[1]), facts.lines, now),
        )
        self._delete_symbols_for(ws, [facts.path], "?")
        self.conn.execute("DELETE FROM imports WHERE workspace=? AND path=?", (ws, facts.path))
        self.conn.execute("DELETE FROM calls WHERE workspace=? AND path=?", (ws, facts.path))
        self.conn.execute("DELETE FROM strings WHERE workspace=? AND path=?", (ws, facts.path))

        name_to_id: dict[str, int] = {}
        for sym in facts.symbols:
            cur = self.conn.execute(
                "INSERT INTO symbols (workspace, path, name, qualified_name, kind, start_line, end_line,"
                " signature, doc, parent, rank) VALUES (?,?,?,?,?,?,?,?,?,?,0)",
                (ws, facts.path, sym.name, sym.qualified_name, sym.kind, sym.start_line, sym.end_line,
                 sym.signature, sym.doc, sym.parent),
            )
            sid = int(cur.lastrowid)
            name_to_id[sym.qualified_name] = sid
            try:
                self.conn.execute(
                    "INSERT INTO symbols_fts (workspace, symbol_id, name, qualified_name, kind, doc, signature)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (ws, sid, sym.name, sym.qualified_name, sym.kind, sym.doc, sym.signature),
                )
            except sqlite3.OperationalError:
                pass
        if facts.imports:
            self.conn.executemany(
                "INSERT INTO imports (workspace, path, module, names, resolved_path, line) VALUES (?,?,?,?,?,?)",
                [(ws, facts.path, imp.module, "\n".join(imp.names), "", imp.line) for imp in facts.imports],
            )
        if facts.calls:
            self.conn.executemany(
                "INSERT INTO calls (workspace, path, from_symbol_id, from_q, name, line, kind) VALUES (?,?,?,?,?,?,?)",
                [(ws, facts.path, name_to_id.get(c.from_q, 0), c.from_q, c.name, c.line, c.kind) for c in facts.calls],
            )
        if facts.inherits:
            self.conn.executemany(
                "INSERT INTO calls (workspace, path, from_symbol_id, from_q, name, line, kind) VALUES (?,?,?,?,?,?,?)",
                [(ws, facts.path, name_to_id.get(inherit.from_q, 0), inherit.from_q, inherit.base,
                  inherit.line, "inherit") for inherit in facts.inherits],
            )
        if facts.strings:
            self.conn.executemany(
                "INSERT INTO strings (workspace, path, value, line) VALUES (?,?,?,?)",
                [(ws, facts.path, value, line) for value, line in facts.strings],
            )
        return list(name_to_id.values())

    def resolve_edges(self, ws: str, *, paths: Iterable[str] | None = None, names: Iterable[str] | None = None) -> int:
        """Resolve call/inherit/contains/dynamic edges.

        ``paths=None`` rebuilds the whole workspace graph. With ``paths`` only edges sourced from
        those files are rebuilt; ``names`` additionally rebuilds incoming edges whose callee name
        changed (symbol rows were re-inserted with new ids).
        """
        full = paths is None
        path_list = [str(p) for p in paths] if paths is not None else []
        name_list = sorted({str(n).lower() for n in (names or []) if str(n)})

        if full:
            self.conn.execute("DELETE FROM edges WHERE workspace=?", (ws,))
        else:
            for start_at in range(0, len(path_list), 400):
                chunk = path_list[start_at:start_at + 400]
                marks = ",".join("?" for _ in chunk)
                self.conn.execute(f"DELETE FROM edges WHERE workspace=? AND path IN ({marks})", [ws, *chunk])
            for start_at in range(0, len(name_list), 400):
                chunk = name_list[start_at:start_at + 400]
                marks = ",".join("?" for _ in chunk)
                self.conn.execute(
                    f"DELETE FROM edges WHERE workspace=? AND kind IN ('call','inherit','dynamic') AND dst_name IN ({marks})",
                    [ws, *chunk],
                )

        symbols = self.conn.execute(
            "SELECT id, path, name, qualified_name, kind, parent FROM symbols WHERE workspace=?", (ws,)
        ).fetchall()
        by_name: dict[str, list[tuple[int, str]]] = {}
        id_by_q: dict[tuple[str, str], int] = {}
        for row in symbols:
            by_name.setdefault(str(row["name"]).lower(), []).append((int(row["id"]), str(row["path"])))
            id_by_q[(str(row["path"]), str(row["qualified_name"]))] = int(row["id"])

        def resolve(name: str, src_path: str) -> tuple[int | None, bool]:
            candidates = by_name.get(str(name or "").lower()) or []
            if not candidates:
                return None, False
            same = [sid for sid, p in candidates if p == src_path]
            if len(same) == 1:
                return same[0], False
            if same:
                return same[0], True
            if len(candidates) == 1:
                return candidates[0][0], False
            return candidates[0][0], True

        if full:
            calls = self.conn.execute(
                "SELECT path, from_symbol_id, from_q, name, line, kind FROM calls WHERE workspace=?", (ws,)
            ).fetchall()
        else:
            calls = []
            for start_at in range(0, len(path_list), 400):
                chunk = path_list[start_at:start_at + 400]
                marks = ",".join("?" for _ in chunk)
                calls.extend(self.conn.execute(
                    f"SELECT path, from_symbol_id, from_q, name, line, kind FROM calls"
                    f" WHERE workspace=? AND path IN ({marks})", [ws, *chunk]
                ).fetchall())
            for start_at in range(0, len(name_list), 400):
                chunk = name_list[start_at:start_at + 400]
                marks = ",".join("?" for _ in chunk)
                calls.extend(self.conn.execute(
                    f"SELECT path, from_symbol_id, from_q, name, line, kind FROM calls"
                    f" WHERE workspace=? AND lower(name) IN ({marks}) AND kind IN ('call','inherit','dynamic')",
                    [ws, *chunk]
                ).fetchall())

        edge_rows: list[tuple] = []
        for call in calls:
            dst, ambiguous = resolve(str(call["name"]), str(call["path"]))
            kind = str(call["kind"] or "call")
            if kind == "inherit":
                edge_kind = "inherit"
            elif kind == "dynamic":
                edge_kind = "dynamic"
            else:
                edge_kind = "call"
            if dst is None:
                continue
            edge_rows.append((ws, int(call["from_symbol_id"] or 0), dst, str(call["name"]).lower(),
                              edge_kind, str(call["path"]), int(call["line"] or 0),
                              int(bool(ambiguous or kind == "dynamic"))))

        # containment edges (parent symbol -> child symbol)
        if full:
            contain_symbols = symbols
        else:
            path_set = set(path_list)
            contain_symbols = [row for row in symbols if str(row["path"]) in path_set]
        for row in contain_symbols:
            parent_q = str(row["parent"] or "")
            if not parent_q:
                continue
            parent_id = id_by_q.get((str(row["path"]), parent_q))
            if parent_id:
                edge_rows.append((ws, parent_id, int(row["id"]), str(row["name"]).lower(), "contains",
                                  str(row["path"]), 0, 0))

        # dynamic dispatch: a call (or dispatcher-like call argument) whose name also appears as an
        # identifier-like string in the SAME file, and which was not already resolved as a normal call.
        string_index = {
            (str(r["path"]), str(r["value"]).lower())
            for r in self.conn.execute("SELECT DISTINCT path, value FROM strings WHERE workspace=?", (ws,)).fetchall()
        }
        if string_index:
            resolved_call_pairs = {
                (int(r[1] or 0), r[3]) for r in edge_rows if r[4] == "call"
            }
            for call in calls:
                if str(call["kind"] or "call") == "inherit":
                    continue
                low = str(call["name"]).lower()
                src_id = int(call["from_symbol_id"] or 0)
                path = str(call["path"])
                explicit_dynamic = str(call["kind"] or "call") == "dynamic"
                if not explicit_dynamic and (path, low) not in string_index:
                    continue
                if low not in by_name or (src_id, low) in resolved_call_pairs:
                    continue
                dst, _amb = resolve(str(call["name"]), path)
                if dst is not None:
                    edge_rows.append((ws, src_id, dst, low, "dynamic", path, int(call["line"] or 0), 1))
                    resolved_call_pairs.add((src_id, low))

        # resolved import paths
        all_files = {
            str(row["path"]) for row in self.conn.execute("SELECT path FROM files WHERE workspace=?", (ws,)).fetchall()
        }
        if full:
            imports = self.conn.execute(
                "SELECT path, module FROM imports WHERE workspace=?", (ws,)).fetchall()
        else:
            imports = []
            for start_at in range(0, len(path_list), 400):
                chunk = path_list[start_at:start_at + 400]
                marks = ",".join("?" for _ in chunk)
                imports.extend(self.conn.execute(
                    f"SELECT path, module FROM imports WHERE workspace=? AND path IN ({marks})", [ws, *chunk]
                ).fetchall())
        updates = [
            (_resolve_import_path(str(imp["path"]), str(imp["module"]), all_files), ws, str(imp["path"]), str(imp["module"]))
            for imp in imports
        ]
        if updates:
            self.conn.executemany(
                "UPDATE imports SET resolved_path=? WHERE workspace=? AND path=? AND module=?", updates
            )
        if edge_rows:
            self.conn.executemany(
                "INSERT INTO edges (workspace, src_symbol_id, dst_symbol_id, dst_name, kind, path, line, dynamic)"
                " VALUES (?,?,?,?,?,?,?,?)", edge_rows
            )
        self.conn.commit()
        return len(edge_rows)

    def compute_pagerank(self, ws: str, *, iterations: int = 12, damping: float = 0.85) -> None:
        rows = self.conn.execute("SELECT id FROM symbols WHERE workspace=?", (ws,)).fetchall()
        ids = [int(r["id"]) for r in rows]
        if not ids:
            return
        weights = {"call": 1.0, "inherit": 1.0, "dynamic": 0.8, "contains": 0.2}
        outgoing: dict[int, list[tuple[int, float]]] = {sid: [] for sid in ids}
        edges = self.conn.execute(
            "SELECT src_symbol_id, dst_symbol_id, kind, dynamic FROM edges WHERE workspace=?"
            " AND src_symbol_id!=0 AND dst_symbol_id IS NOT NULL", (ws,)
        ).fetchall()
        for edge in edges:
            src, dst = int(edge["src_symbol_id"]), int(edge["dst_symbol_id"])
            if src in outgoing and dst in outgoing:
                outgoing[src].append((dst, weights.get(str(edge["kind"]), 0.5)))
        n = len(ids)
        rank = {sid: 1.0 / n for sid in ids}
        dangling = [sid for sid in ids if not outgoing[sid]]
        for _ in range(iterations):
            new = {sid: (1.0 - damping) / n for sid in ids}
            dangling_sum = sum(rank[sid] for sid in dangling) * damping / n
            if dangling_sum:
                for sid in ids:
                    new[sid] += dangling_sum
            for src in ids:
                out = outgoing[src]
                if not out:
                    continue
                share = damping * rank[src] / sum(w for _dst, w in out)
                for dst, w in out:
                    new[dst] += share * w
            rank = new
        max_rank = max(rank.values()) or 1.0
        self.conn.executemany(
            "UPDATE symbols SET rank=? WHERE id=?",
            [(round(rank[sid] / max_rank, 6), sid) for sid in ids],
        )
        self.conn.commit()

    def set_index_meta(self, ws: str, *, root: str, index_hash: str) -> None:
        self.set_meta(ws, "root", root)
        self.set_meta(ws, "index_hash", index_hash)
        self.set_meta(ws, "indexed_at", _now_iso())
        self.conn.commit()


def _resolve_import_path(src_path: str, module: str, all_files: set[str]) -> str:
    src_dir = Path(src_path).parent
    if not module:
        return ""
    if module.startswith("."):
        # python relative import: level dots + module
        level = 0
        while level < len(module) and module[level] == ".":
            level += 1
        base = Path(src_path).parent
        for _ in range(level - 1):
            base = base.parent
        rest = module[level:].replace(".", "/")
        candidate = str((base / (rest + ".py")).as_posix())
        if candidate in all_files:
            return candidate
        candidate = str((base / rest / "__init__.py").as_posix())
        return candidate if candidate in all_files else ""
    if module.startswith(("./", "../")):
        rest = module
        base = Path(src_path).parent
        target = (base / rest).as_posix()
        cleaned = _normpath(target)
        for suffix in ("", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", "/index.ts", "/index.tsx", "/index.js"):
            cand = cleaned + suffix
            if cand in all_files:
                return cand
        return ""
    # absolute-ish python module or package
    dotted = module.lstrip(".").replace(".", "/")
    for prefix in ("", "src/"):
        for suffix in (".py", "/__init__.py"):
            cand = f"{prefix}{dotted}{suffix}"
            if cand in all_files:
                return cand
    return ""


def _normpath(path: str) -> str:
    parts: list[str] = []
    for part in Path(path).as_posix().split("/"):
        if part in {"", "."}:
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    return "/".join(parts)
