"""Workspace indexer for the shared code graph (full + incremental)."""

from __future__ import annotations

import fnmatch
import hashlib
import os
import time
from pathlib import Path
from typing import Iterable

from .extract import DEFAULT_INCLUDE, extract_file, lang_for
from .store import GraphStore, _now_iso, workspace_key
from .subprojects import read_marker

DEFAULT_EXCLUDED_DIRS = {
    ".git", "node_modules", "__pycache__", ".pytest_cache", ".hypothesis", ".mypy_cache",
    ".ruff_cache", "dist", "build", "references", "db", "tmp", "recordings", "assets",
    ".decisions", ".venv", "venv", ".idea", ".vscode", ".next", "coverage", ".turbo",
    "llama_index_storage", "decisions.app", "installer", "packs",
}
DEFAULT_EXCLUDED_PREFIXES = (
    "distr/seed-corpus-pack/",
    "plugins/community-skills-pack/skills/",
    "docs/release-evidence/",
)
MAX_FILE_BYTES = 400_000
MAX_AVG_LINE = 500


def load_config(root: str | Path) -> dict:
    marker = read_marker(root)
    config = {
        "include": list(DEFAULT_INCLUDE),
        "exclude": list(marker.get("exclude") or []),
        "excludePrefixes": list(marker.get("excludePrefixes") or DEFAULT_EXCLUDED_PREFIXES),
        "maxFileBytes": int(marker.get("maxFileBytes") or MAX_FILE_BYTES),
    }
    if marker.get("include"):
        config["include"] = [s if s.startswith(".") else f".{s}" for s in marker["include"]]
    return config


def _excluded(rel: str, config: dict) -> bool:
    for prefix in config["excludePrefixes"]:
        if rel.startswith(prefix):
            return True
    for pattern in config["exclude"]:
        if fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(Path(rel).name, pattern):
            return True
    return False


def _looks_minified(raw: bytes) -> bool:
    sample = raw[:4096]
    if not sample:
        return False
    lines = sample.split(b"\n")
    avg = len(sample) / max(1, len(lines))
    return avg > MAX_AVG_LINE and len(raw) > 20_000


def iter_source_files(root: str | Path, config: dict | None = None) -> list[tuple[str, Path, str, int, int]]:
    """Walk the workspace and return (relative path, abs path, lang, mtime_ns, size)."""
    base = Path(root).expanduser().resolve()
    cfg = config or load_config(base)
    include = set(cfg["include"])
    found: list[tuple[str, Path, str, int, int]] = []
    for current, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in DEFAULT_EXCLUDED_DIRS and not _excluded(
            (Path(current) / d).relative_to(base).as_posix() + "/", cfg)]
        for name in files:
            suffix = Path(name).suffix.lower()
            if suffix not in include:
                continue
            path = Path(current) / name
            rel = path.relative_to(base).as_posix()
            if _excluded(rel, cfg):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            if stat.st_size == 0 or stat.st_size > cfg["maxFileBytes"]:
                continue
            found.append((rel, path, lang_for(rel) or "unknown", stat.st_mtime_ns, stat.st_size))
    found.sort(key=lambda item: item[0])
    return found


def _sha256(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _compute_index_hash(store: GraphStore, ws: str) -> str:
    rows = store.conn.execute(
        "SELECT path, sha256 FROM files WHERE workspace=? ORDER BY path", (ws,)
    ).fetchall()
    digest = hashlib.sha256()
    for row in rows:
        digest.update(f"{row['path']}:{row['sha256']}\n".encode("utf-8"))
    return digest.hexdigest()


def _iter_only_paths(
    base: Path,
    only_paths: Iterable[str],
    config: dict,
) -> list[tuple[str, Path, str, int, int]]:
    """Fast-path: stat only the explicitly requested relative paths without walking the workspace."""
    include = set(config["include"])
    found: list[tuple[str, Path, str, int, int]] = []
    seen: set[str] = set()
    for raw_rel in only_paths:
        rel = Path(str(raw_rel)).as_posix().lstrip("./")
        if not rel or rel in seen:
            continue
        seen.add(rel)
        if Path(rel).suffix.lower() not in include or _excluded(rel, config):
            continue
        path = base / rel
        try:
            stat = path.stat()
        except OSError:
            continue
        if not path.is_file() or stat.st_size == 0 or stat.st_size > config["maxFileBytes"]:
            continue
        found.append((rel, path, lang_for(rel) or "unknown", stat.st_mtime_ns, stat.st_size))
    found.sort(key=lambda item: item[0])
    return found


def index_workspace(
    root: str | Path,
    *,
    full: bool = False,
    only_paths: Iterable[str] | None = None,
    store: GraphStore | None = None,
    force: bool = False,
    verify_content: bool = False,
) -> dict:
    """Index (or incrementally refresh) a workspace. Returns stats including index_hash."""
    started = time.perf_counter()
    base = Path(root).expanduser().resolve()
    ws = workspace_key(base)
    config = load_config(base)
    owned_store = store is None
    st = store or GraphStore()
    try:
        if full or force:
            st.wipe_workspace(ws)

        existing = st.existing_files(ws)
        only = {Path(str(p)).as_posix().lstrip("./") for p in only_paths} if only_paths else None
        if not full and only is not None:
            found = _iter_only_paths(base, only, config)
        else:
            found = iter_source_files(base, config)
        found_map = {(rel): (path, lang, mtime_ns, size) for rel, path, lang, mtime_ns, size in found}

        if not full and only is not None:
            removed = [rel for rel in only if rel in existing and rel not in found_map]
        else:
            removed = [rel for rel in existing if rel not in found_map]

        changed: list[str] = []
        old_names = {}
        if verify_content and existing:
            for row in st.conn.execute("SELECT path,name FROM symbols WHERE workspace=?", (ws,)):
                old_names.setdefault(row["path"], set()).add(row["name"].lower())
        unchanged = 0
        skipped_minified = 0
        parsed_symbols = 0
        for rel, (path, lang, mtime_ns, size) in found_map.items():
            if only is not None and rel not in only:
                continue
            prior = existing.get(rel)
            if not verify_content and not full and prior and prior["mtime_ns"] == mtime_ns and prior["size"] == size:
                unchanged += 1
                continue
            try:
                raw = path.read_bytes()
            except OSError:
                continue
            if _looks_minified(raw):
                if verify_content and prior:
                    removed.append(rel)
                skipped_minified += 1
                continue
            sha = _sha256(raw)
            if not full and prior and prior["sha256"] == sha:
                # touched but content identical: refresh mtime only
                st.conn.execute(
                    "UPDATE files SET mtime_ns=?, size=? WHERE workspace=? AND path=?",
                    (mtime_ns, size, ws, rel),
                )
                unchanged += 1
                continue
            source = raw.decode("utf-8", errors="replace")
            facts = extract_file(rel, source, lang=lang, sha256=sha)
            st.write_file_facts(ws, facts, (mtime_ns, size))
            parsed_symbols += len(facts.symbols)
            changed.append(rel)

        if removed:
            st.delete_paths(ws, removed)

        changed_names: set[str] = set()
        if changed:
            rows = st.conn.execute(
                f"SELECT DISTINCT name FROM symbols WHERE workspace=? AND path IN ({','.join('?' for _ in changed)})",
                [ws, *changed],
            ).fetchall() if len(changed) <= 400 else []
            if len(changed) > 400:
                rows = st.conn.execute("SELECT DISTINCT name FROM symbols WHERE workspace=?", (ws,)).fetchall()
            changed_names = {str(r["name"]).lower() for r in rows}

        for rel in changed + removed:
            changed_names.update(old_names.get(rel, ()))
        rebuilt_edges = 0
        if full or force or changed or removed:
            st.conn.commit()
            if full or force:
                rebuilt_edges = st.resolve_edges(ws)
            else:
                rebuilt_edges = st.resolve_edges(ws, paths=[*changed, *removed], names=changed_names)
            st.compute_pagerank(ws)

        if full or force or not existing:
            # clean stale rows for files that were skipped (minified etc.) on non-incremental runs
            pass

        st.conn.commit()
        index_hash = _compute_index_hash(st, ws)
        st.set_index_meta(ws, root=str(base), index_hash=index_hash)
        files_total = int(st.conn.execute(
            "SELECT COUNT(*) FROM files WHERE workspace=?", (ws,)).fetchone()[0])
        symbols_total = int(st.conn.execute(
            "SELECT COUNT(*) FROM symbols WHERE workspace=?", (ws,)).fetchone()[0])
        edges_total = int(st.conn.execute(
            "SELECT COUNT(*) FROM edges WHERE workspace=?", (ws,)).fetchone()[0])
        stats = {
            "workspace": ws,
            "root": str(base),
            "index_hash": index_hash,
            "full": bool(full or force),
            "files_found": len(found),
            "files_indexed": len(changed),
            "files_unchanged": unchanged,
            "files_removed": len(removed),
            "files_skipped_minified": skipped_minified,
            "files_total": files_total,
            "symbols_total": symbols_total,
            "symbols_parsed": parsed_symbols,
            "edges_total": edges_total,
            "edges_rebuilt": rebuilt_edges,
            "duration_ms": round((time.perf_counter() - started) * 1000.0, 1),
            "completed_at": _now_iso(),
        }
        return stats
    finally:
        if owned_store:
            st.close()


def workspace_stats(root: str | Path, *, store: GraphStore | None = None) -> dict:
    base = Path(root).expanduser().resolve()
    ws = workspace_key(base)
    owned = store is None
    st = store or GraphStore()
    try:
        meta = {row["key"]: row["value"] for row in st.conn.execute(
            "SELECT key, value FROM meta WHERE workspace=?", (ws,)).fetchall()}
        files = int(st.conn.execute("SELECT COUNT(*) FROM files WHERE workspace=?", (ws,)).fetchone()[0])
        symbols = int(st.conn.execute("SELECT COUNT(*) FROM symbols WHERE workspace=?", (ws,)).fetchone()[0])
        edges = int(st.conn.execute("SELECT COUNT(*) FROM edges WHERE workspace=?", (ws,)).fetchone()[0])
        dynamic = int(st.conn.execute(
            "SELECT COUNT(*) FROM edges WHERE workspace=? AND kind='dynamic'", (ws,)).fetchone()[0])
        ambiguous = int(st.conn.execute(
            "SELECT COUNT(*) FROM edges WHERE workspace=? AND kind='call' AND dynamic=1", (ws,)).fetchone()[0])
        return {
            "workspace": ws,
            "root": meta.get("root") or str(base),
            "index_hash": meta.get("index_hash") or "",
            "indexed_at": meta.get("indexed_at") or "",
            "files": files,
            "symbols": symbols,
            "edges": edges,
            "dynamic_edges": dynamic,
            "ambiguous_edges": ambiguous,
        }
    finally:
        if owned:
            st.close()
