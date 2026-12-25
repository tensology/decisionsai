"""Content-addressed state store: snapshots of workspace files + run artifacts."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SKIP_DIRS = {
    ".git", "node_modules", "__pycache__", ".pytest_cache", ".hypothesis", ".mypy_cache",
    ".ruff_cache", "db", "tmp", "references", ".venv", "venv", "dist", "build", "logs",
    ".decisions", "assets", "recordings", ".next", "coverage",
}
MAX_FILES = 4000
MAX_TOTAL_BYTES = 40 * 1024 * 1024


def state_dir() -> Path:
    explicit = (os.environ.get("DECISIONS_STATE_DIR") or "").strip()
    if explicit:
        return Path(explicit)
    try:
        from distr.core.paths import DB_DIR

        return Path(DB_DIR) / "state_store"
    except Exception:
        return Path(__file__).resolve().parents[3] / "db" / "state_store"


def _objects_dir() -> Path:
    path = state_dir() / "objects"
    path.mkdir(parents=True, exist_ok=True)
    return path


def blob_path(sha: str) -> Path:
    return _objects_dir() / sha[:2] / sha


def put_bytes(data: bytes) -> str:
    sha = hashlib.sha256(data).hexdigest()
    target = blob_path(sha)
    if not target.is_file():
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(target.name + f".{os.getpid()}.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, target)
    return sha


def get_bytes(sha: str) -> bytes | None:
    path = blob_path(sha)
    try:
        return path.read_bytes()
    except OSError:
        return None


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")


def put_json(value: Any) -> tuple[str, str]:
    """Store canonical JSON; returns (sha, canonical_text_digest)."""
    text = _canonical(value)
    return put_bytes(text), hashlib.sha256(text).hexdigest()


def get_json(sha: str) -> Any | None:
    data = get_bytes(sha)
    if data is None:
        return None
    try:
        return json.loads(data.decode("utf-8"))
    except Exception:
        return None


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _walk_files(root: Path) -> list[Path]:
    found: list[Path] = []
    for current, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS and not d.startswith(".")]
        for name in sorted(files):
            if name.startswith(".") and name not in {".gitignore"}:
                continue
            found.append(Path(current) / name)
    return sorted(found, key=lambda p: p.relative_to(root).as_posix())


def tree_digest(files: dict[str, dict[str, Any]]) -> str:
    digest = hashlib.sha256()
    for rel in sorted(files):
        digest.update(f"{rel}:{files[rel].get('sha')}\n".encode("utf-8"))
    return digest.hexdigest()


def snapshot_workspace(root: str | Path, *, include_content: bool = True) -> dict[str, Any]:
    """Snapshot the workspace files into CAS; returns a manifest (also stored in CAS)."""
    base = Path(root).expanduser().resolve()
    files: dict[str, dict[str, Any]] = {}
    total = 0
    for index, path in enumerate(_walk_files(base)):
        if index >= MAX_FILES:
            break
        try:
            data = path.read_bytes()
        except OSError:
            continue
        rel = path.relative_to(base).as_posix()
        sha = hashlib.sha256(data).hexdigest()
        stored = False
        if include_content and total + len(data) <= MAX_TOTAL_BYTES:
            put_bytes(data)
            stored = True
            total += len(data)
        files[rel] = {"sha": sha, "size": len(data), "stored": stored}
    manifest = {
        "schema": 1,
        "root": str(base),
        "created_at": _now(),
        "files": files,
        "tree_digest": tree_digest(files),
        "complete": all(meta.get("stored") for meta in files.values()),
        "git": _git_state(base),
    }
    manifest_sha, _digest = put_json(manifest)
    manifest["manifest_sha"] = manifest_sha
    return manifest


def _git_state(root: Path) -> dict[str, Any]:
    import subprocess

    def _git(*args: str) -> str:
        try:
            proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=10)
            return (proc.stdout or "").strip()
        except Exception:
            return ""

    head = _git("rev-parse", "HEAD")
    if not head:
        return {}
    return {"head": head, "branch": _git("rev-parse", "--abbrev-ref", "HEAD")}


def materialise_manifest(manifest: dict[str, Any], dest: str | Path) -> dict[str, Any]:
    """Write a snapshot's stored files into ``dest`` and return the recomputed tree digest."""
    target = Path(dest)
    target.mkdir(parents=True, exist_ok=True)
    written: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for rel, meta in (manifest.get("files") or {}).items():
        if not meta.get("stored"):
            missing.append(rel)
            continue
        data = get_bytes(str(meta.get("sha")))
        if data is None:
            missing.append(rel)
            continue
        path = target / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        written[rel] = meta
    return {"files": len(written), "missing": missing, "tree_digest": tree_digest(written),
            "complete": not missing}


def store_stats() -> dict[str, Any]:
    objects = _objects_dir()
    files = [p for p in objects.rglob("*") if p.is_file()] if objects.is_dir() else []
    return {"state_dir": str(state_dir()), "objects": len(files),
            "bytes": sum(p.stat().st_size for p in files),
            "runs": len(list((state_dir() / "runs").iterdir())) if (state_dir() / "runs").is_dir() else 0}
