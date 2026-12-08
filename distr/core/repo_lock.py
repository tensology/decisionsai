"""Advisory per-repo writer registry for main-only concurrent-edit attribution.

Keeps all work on ``main`` without creating branches or git worktrees.
Lock state lives under ``/tmp/decisions-repo-locks`` so it never dirties
any project repository.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

_THREAD_LOCK = threading.Lock()
_LOCK_DIR = Path(tempfile.gettempdir()) / "decisions-repo-locks"
_STALE_SECONDS = 3600.0


def _lock_file_for(repo_path: str | Path) -> Path:
    resolved = str(Path(repo_path).expanduser().resolve())
    digest = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:24]
    return _LOCK_DIR / f"{digest}.json"


def _read_writers(lock_path: Path) -> dict[str, dict[str, Any]]:
    if not lock_path.exists():
        return {}
    try:
        raw = json.loads(lock_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
    except Exception:
        return {}
    now = time.time()
    return {
        k: v
        for k, v in raw.items()
        if isinstance(v, dict) and (now - float(v.get("ts") or 0.0)) < _STALE_SECONDS
    }


def _write_writers(lock_path: Path, writers: dict[str, dict[str, Any]]) -> None:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    if not writers:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass
        return
    tmp = lock_path.with_suffix(f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(writers, sort_keys=True), encoding="utf-8")
    os.replace(tmp, lock_path)


def register_repo_writer(repo_path: str | Path, writer_id: str) -> list[str]:
    """Register ``writer_id`` as active on ``repo_path``; return other active writer IDs."""
    if not repo_path or not writer_id:
        return []
    lock_path = _lock_file_for(repo_path)
    with _THREAD_LOCK:
        writers = _read_writers(lock_path)
        others = sorted(w for w in writers if w != writer_id)
        for existing_id, info in writers.items():
            if existing_id != writer_id and isinstance(info, dict):
                seen = set(info.get("seen_others") or [])
                seen.add(writer_id)
                info["seen_others"] = sorted(seen)
        writers[writer_id] = {"pid": os.getpid(), "ts": time.time(), "seen_others": list(others)}
        _write_writers(lock_path, writers)
        return others


def unregister_repo_writer(repo_path: str | Path, writer_id: str) -> list[str]:
    """Unregister ``writer_id`` from ``repo_path``; return all writers that overlapped its window."""
    if not repo_path or not writer_id:
        return []
    lock_path = _lock_file_for(repo_path)
    with _THREAD_LOCK:
        writers = _read_writers(lock_path)
        mine = writers.pop(writer_id, None)
        seen = set(mine.get("seen_others") or []) if isinstance(mine, dict) else set()
        others = sorted(seen | set(writers.keys()))
        _write_writers(lock_path, writers)
        return others


def active_repo_writers(repo_path: str | Path, *, exclude: str | None = None) -> list[str]:
    """Return active writer IDs registered on ``repo_path``."""
    if not repo_path:
        return []
    lock_path = _lock_file_for(repo_path)
    with _THREAD_LOCK:
        writers = _read_writers(lock_path)
        return sorted(w for w in writers if w != exclude)


@contextmanager
def track_repo_writer(repo_path: str | Path, writer_id: str) -> Iterator[dict[str, Any]]:
    """Context manager tracking concurrent writers during a step window on ``main``."""
    state: dict[str, Any] = {"shared_tree": False, "external_writers": []}
    before_others = register_repo_writer(repo_path, writer_id)
    if before_others:
        state["shared_tree"] = True
        state["external_writers"] = list(before_others)
    try:
        yield state
    finally:
        after_others = unregister_repo_writer(repo_path, writer_id)
        merged = sorted(set(state["external_writers"]) | set(after_others))
        if merged:
            state["shared_tree"] = True
            state["external_writers"] = merged
