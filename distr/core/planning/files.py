"""Planning files are the source of truth.

Each plan item lives as a file in its project's ``.planning`` folder. The database keeps
only an index row (id, workspace, type, title, path, content hash, order, timestamps).
Saves write the file atomically, refresh the hash and keep a dated copy under
``.planning/history/<item-id>/``. An edit made outside Decisions is simply the truth.
"""
from __future__ import annotations

import hashlib
import os
import tempfile
import time
from pathlib import Path

PLAN_DIR = ".planning"
LEGACY_PLAN_DIR = "planning"
HISTORY_DIR = "history"
SUFFIXES = {"markdown": ".md", "mermaid": ".mmd", "html": ".html", "wire": ".wire"}


def content_hash(content):
    return hashlib.sha256((content or "").encode("utf-8")).hexdigest()


def project_plan_dir(project_root) -> Path:
    """Where new planning files are written: ``<project>/.planning``."""
    return Path(project_root).expanduser().resolve() / PLAN_DIR


def readable_plan_dir(project_root) -> Path:
    """``.planning``, or the plain ``planning`` folder of a project that was not migrated."""
    current = project_plan_dir(project_root)
    legacy = current.parent / LEGACY_PLAN_DIR
    return legacy if not current.is_dir() and legacy.is_dir() else current


def legacy_fallback(path) -> Path | None:
    """The same file under a plain ``planning`` folder, for folders not yet migrated."""
    parts = list(Path(path).parts)
    for index in range(len(parts) - 1, -1, -1):
        if parts[index] == PLAN_DIR:
            parts[index] = LEGACY_PLAN_DIR
            return Path(*parts)
    return None


def read_item_file(file_path) -> str | None:
    """The item's file text, falling back to plain ``planning/``. None when there is no file."""
    if not file_path:
        return None
    path = Path(file_path).expanduser()
    for candidate in (path, legacy_fallback(path)):
        if candidate is None:
            continue
        try:
            with open(candidate, encoding="utf-8", newline="") as stream:
                return stream.read()
        except (OSError, UnicodeDecodeError):
            continue
    return None


def managed_target(workspace, item):
    root = Path(workspace.root_path).expanduser().resolve()
    target = Path(item.file_path).expanduser().resolve()
    if root not in target.parents:
        raise ValueError("The plan item path is outside the managed planning folder. Resolve the project link before saving.")
    return target


def disk_hash(target):
    text = read_item_file(target)
    return content_hash(text) if text is not None else None


def atomic_write(target: Path, text: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    staged = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="", dir=target.parent,
                                         prefix=".decisions-plan-", delete=False) as stream:
            staged = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staged, target)
    finally:
        if staged and staged.exists():
            staged.unlink()


def history_copy(workspace, item, text: str, revision: int | None = None) -> Path:
    """Write ``.planning/history/<item-id>/<timestamp>[-r<revision>].<ext>`` and return it."""
    root = Path(workspace.root_path).expanduser().resolve()
    suffix = Path(item.file_path or "").suffix or SUFFIXES.get(item.content_format or "", ".txt")
    stamp = time.strftime("%Y%m%dT%H%M%S", time.gmtime())
    name = f"{stamp}-r{int(revision)}{suffix}" if revision else f"{stamp}{suffix}"
    target = root / HISTORY_DIR / str(item.id) / name
    atomic_write(target, text)
    return target


def write_item_file(workspace, item, text: str, revision: int | None = None) -> str:
    """Atomically write the item's file plus a dated history copy; return the new content hash."""
    target = managed_target(workspace, item)
    text = text or ""
    atomic_write(target, text)
    history_copy(workspace, item, text, revision)
    return content_hash(text)


def item_text(file_path, stored) -> str:
    """Content for a query row: the file when present, else the stored database text."""
    text = read_item_file(file_path)
    return text if text is not None else (stored or "")
