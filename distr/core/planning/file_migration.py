"""One-time move of planning documents from settings.db into each project's .planning folder.

Stages (each one is safe to re-run and supports ``dry_run``):
  export_items      - write every plan item, workspace details (plan.json) and revision
                      history copies into the workspace folder, then verify sha256.
  rename_folders    - rename ``<project>/planning`` to ``<project>/.planning`` (merging into
                      an existing legacy ``.planning`` without overwriting) and repoint the
                      ``plan_workspaces.root_path`` / ``plan_items.file_path`` index rows.
  clear_db_content  - empty ``plan_items.content`` for items whose file is verified.

Uses plain sqlite3 so it runs while Decisions is stopped and in tests.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

PLAN_DIR = ".planning"
LEGACY_DIR = "planning"
HISTORY_DIR = "history"
PLAN_FILE = "plan.json"
SUFFIX = {"markdown": ".md", "mermaid": ".mmd", "html": ".html", "wire": ".wire"}


def sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def slug(value: str) -> str:
    clean = re.sub(r"[^a-z0-9]+", "-", str(value or "item").lower()).strip("-")
    return clean[:64] or "item"


def atomic_write(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".decisions-plan-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, target)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def read_text(path: Path) -> str | None:
    try:
        with open(path, encoding="utf-8", newline="") as stream:
            return stream.read()
    except FileNotFoundError:
        return None


def _stamp(value: Any) -> str:
    text = str(value or "")
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(text, fmt).strftime("%Y%m%dT%H%M%S")
        except ValueError:
            continue
    return re.sub(r"[^0-9T]", "", text)[:15] or "00000000T000000"


def item_suffix(file_path: str | None, content_format: str | None) -> str:
    if file_path and Path(file_path).suffix:
        return Path(file_path).suffix
    return SUFFIX.get(content_format or "", ".txt")


def item_target(root: Path, item_id: int, title: str, content_format: str, file_path: str | None) -> Path:
    """Where an item lives inside its workspace root. Paths outside the root are re-homed by file name."""
    if file_path:
        current = Path(file_path).expanduser().resolve()
        if root == current.parent or root in current.parents:
            return current
        return root / current.name
    return root / f"{item_id}-{slug(title)}{item_suffix(None, content_format)}"


def history_path(root: Path, item_id: int, created_at: Any, revision: int, suffix: str) -> Path:
    return root / HISTORY_DIR / str(item_id) / f"{_stamp(created_at)}-r{int(revision)}{suffix}"


def _connect(db_path: str | Path, write: bool) -> sqlite3.Connection:
    if write:
        return sqlite3.connect(str(db_path))
    return sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)


def _workspaces(conn) -> list[dict]:
    cols = ("id", "board_key", "board_provider", "board_name", "project_id", "root_path", "status", "created_at", "modified_at")
    return [dict(zip(cols, row)) for row in conn.execute(f"select {', '.join(cols)} from plan_workspaces order by id")]


def export_items(db_path: str | Path, *, dry_run: bool = False) -> dict[str, Any]:
    conn = _connect(db_path, write=False)
    report: dict[str, Any] = {"items_total": 0, "items_exported": 0, "items_matched": 0, "items_skipped_no_folder": [],
                              "items_rehomed": [], "outside_edits_kept": [], "revisions_total": 0, "revisions_written": 0,
                              "revisions_matched": 0, "plan_files": 0, "mismatches": [], "dry_run": dry_run}
    workspaces = _workspaces(conn)
    by_id = {w["id"]: w for w in workspaces}
    roots: dict[Path, list[dict]] = {}
    for w in workspaces:
        if w["root_path"] and Path(w["root_path"]).expanduser().is_dir():
            roots.setdefault(Path(w["root_path"]).expanduser().resolve(), []).append(w)
    for root, members in roots.items():
        payload = {"format": "decisions-plan-v1", "workspaces": [
            {k: m[k] for k in ("id", "board_key", "board_provider", "board_name", "project_id", "status", "created_at", "modified_at")}
            for m in members]}
        text = json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n"
        if not dry_run:
            atomic_write(root / PLAN_FILE, text)
        report["plan_files"] += 1
    items = conn.execute("select id, workspace_id, title, content, content_format, file_path from plan_items order by id").fetchall()
    report["items_total"] = len(items)
    targets: dict[int, Path] = {}
    for item_id, wid, title, content, fmt, file_path in items:
        w = by_id.get(wid) or {}
        root = Path(w.get("root_path") or "").expanduser().resolve() if w.get("root_path") else None
        if root is None or root not in roots:
            report["items_skipped_no_folder"].append(item_id)
            continue
        content = content or ""
        target = item_target(root, item_id, title, fmt, file_path)
        if file_path and target != Path(file_path).expanduser().resolve():
            report["items_rehomed"].append(item_id)
        targets[item_id] = target
        existing = read_text(target)
        if existing is not None and sha(existing) != sha(content):
            # Keep the outside version as a dated history copy before the database version is written.
            keep = root / HISTORY_DIR / str(item_id) / (
                datetime.fromtimestamp(target.stat().st_mtime).strftime("%Y%m%dT%H%M%S") + "-outside-edit" + target.suffix)
            report["outside_edits_kept"].append(item_id)
            if not dry_run and read_text(keep) is None:
                atomic_write(keep, existing)
        if not dry_run and existing != content:
            atomic_write(target, content)
        report["items_exported"] += 1
        on_disk = content if dry_run else read_text(target)
        if on_disk is not None and sha(on_disk) == sha(content):
            report["items_matched"] += 1
        else:
            report["mismatches"].append(("item", item_id))
    revisions = conn.execute("select r.item_id, r.revision, r.content, r.created_at, i.file_path, i.content_format from plan_item_revisions r join plan_items i on i.id = r.item_id order by r.item_id, r.revision").fetchall()
    report["revisions_total"] = len(revisions)
    for item_id, revision, content, created_at, file_path, fmt in revisions:
        target = targets.get(item_id)
        if target is None:
            continue
        root = next(r for r in roots if r == target.parent or r in target.parents)
        path = history_path(root, item_id, created_at, revision, item_suffix(file_path, fmt))
        content = content or ""
        existing = read_text(path)
        if existing is not None and sha(existing) != sha(content):
            report["mismatches"].append(("revision_exists_different", item_id, revision))
            continue
        if existing is None and not dry_run:
            atomic_write(path, content)
        report["revisions_written"] += 1
        on_disk = content if dry_run else read_text(path)
        if on_disk is not None and sha(on_disk) == sha(content):
            report["revisions_matched"] += 1
        else:
            report["mismatches"].append(("revision", item_id, revision))
    skipped = set(report["items_skipped_no_folder"])
    report["revisions_skipped_no_folder"] = sum(1 for r in revisions if r[0] in skipped)
    report["targets"] = {k: str(v) for k, v in targets.items()}
    conn.close()
    report["passed"] = (not report["mismatches"] and report["items_matched"] == report["items_exported"]
                        and report["revisions_matched"] + report["revisions_skipped_no_folder"] == report["revisions_total"])
    return report


def _merge_move(src: Path, dst: Path, conflicts: list[str], dry_run: bool) -> None:
    """Move ``src`` into ``dst`` without overwriting anything that already exists in ``dst``."""
    for entry in sorted(src.iterdir()):
        target = dst / entry.name
        if entry.is_dir() and not entry.is_symlink():
            if target.exists() and target.is_dir():
                _merge_move(entry, target, conflicts, dry_run)
                if not dry_run:
                    try:
                        entry.rmdir()
                    except OSError:
                        pass
                continue
        if target.exists():
            if entry.is_file() and target.is_file() and read_bytes(entry) == read_bytes(target):
                continue
            conflicts.append(str(entry))
            continue
        if not dry_run:
            target.parent.mkdir(parents=True, exist_ok=True)
            os.rename(entry, target)


def read_bytes(path: Path) -> bytes:
    return path.read_bytes()


def rename_folders(db_path: str | Path, *, dry_run: bool = False) -> dict[str, Any]:
    conn = _connect(db_path, write=not dry_run)
    report: dict[str, Any] = {"renamed": [], "merged": [], "already": [], "missing": [], "conflicts": [], "dry_run": dry_run,
                              "workspace_rows": 0, "item_rows": 0}
    done: set[Path] = set()
    for w in _workspaces(conn):
        root = w["root_path"]
        if not root:
            continue
        old = Path(root).expanduser()
        if old.name != LEGACY_DIR:
            continue
        new = old.with_name(PLAN_DIR)
        resolved = old.resolve() if old.exists() else old
        if resolved not in done:
            done.add(resolved)
            if not old.is_dir():
                if new.is_dir():
                    report["already"].append(str(new))
                else:
                    report["missing"].append(str(old))
                    continue
            elif new.exists():
                conflicts: list[str] = []
                _merge_move(old, new, conflicts, dry_run)
                report["conflicts"].extend(conflicts)
                if not conflicts and not dry_run:
                    _remove_empty_tree(old)
                report["merged"].append(str(old))
            else:
                if not dry_run:
                    os.rename(old, new)
                report["renamed"].append(str(old))
        new_root = str(Path(root).with_name(PLAN_DIR))
        prefix_old, prefix_new = root.rstrip("/") + "/", new_root + "/"
        if not dry_run:
            conn.execute("update plan_workspaces set root_path = ? where id = ?", (new_root, w["id"]))
        report["workspace_rows"] += 1
        for item_id, file_path in conn.execute("select id, file_path from plan_items where workspace_id = ?", (w["id"],)).fetchall():
            if not file_path:
                continue
            resolved_fp = str(Path(file_path).expanduser().resolve()) if Path(file_path).is_absolute() else file_path
            for candidate_old in {prefix_old, str(resolved) + "/"}:
                for path in {file_path, resolved_fp}:
                    if path.startswith(candidate_old):
                        if not dry_run:
                            conn.execute("update plan_items set file_path = ? where id = ?",
                                         (prefix_new + path[len(candidate_old):], item_id))
                        report["item_rows"] += 1
                        break
                else:
                    continue
                break
    if not dry_run:
        conn.commit()
    conn.close()
    report["passed"] = not report["conflicts"]
    return report


def _remove_empty_tree(path: Path) -> None:
    for entry in sorted(path.rglob("*"), key=lambda p: len(p.parts), reverse=True):
        if entry.is_dir():
            try:
                entry.rmdir()
            except OSError:
                pass
    try:
        path.rmdir()
    except OSError:
        pass


def set_index_paths(db_path: str | Path, targets: dict[int, str]) -> int:
    """Record the exported file path and content hash for each item (index only)."""
    conn = _connect(db_path, write=True)
    count = 0
    for item_id, path in targets.items():
        text = read_text(Path(path))
        if text is None:
            continue
        conn.execute("update plan_items set file_path = ?, content_hash = ? where id = ?", (path, sha(text), int(item_id)))
        count += 1
    conn.commit()
    conn.close()
    return count


def clear_db_content(db_path: str | Path, *, dry_run: bool = False) -> dict[str, Any]:
    """Empty plan_items.content only where the file exists and matches the stored hash and content."""
    conn = _connect(db_path, write=not dry_run)
    report = {"cleared": 0, "kept_no_file": [], "kept_mismatch": [], "dry_run": dry_run}
    for item_id, content, file_path in conn.execute("select id, content, file_path from plan_items").fetchall():
        text = read_text(Path(file_path)) if file_path else None
        if text is None:
            report["kept_no_file"].append(item_id)
            continue
        if content and sha(text) != sha(content):
            report["kept_mismatch"].append(item_id)
            continue
        if not dry_run:
            conn.execute("update plan_items set content = '', content_hash = ? where id = ?", (sha(text), item_id))
        report["cleared"] += 1
    if not dry_run:
        conn.commit()
    conn.close()
    return report
