"""Atomic evidence writes that a ticket rerun can replace.

A later run must not fail because an earlier run already wrote the same
evidence, packet, or receipt path. The previous bytes are kept beside the
current file for audit.
"""
from __future__ import annotations

import os
from pathlib import Path
from tempfile import NamedTemporaryFile


def archive_previous(path: Path) -> Path | None:
    """Copy an existing regular evidence file to a previous-version name."""
    if path.is_symlink() or not path.is_file():
        return None
    stamp = path.stat().st_mtime_ns
    archived = path.with_name(f"{path.stem}.previous-{stamp}{path.suffix}")
    if not archived.exists():
        archived.write_bytes(path.read_bytes())
    return archived


def replace_evidence_bytes(path: Path, data: bytes) -> Path:
    """Write ``data`` to ``path`` atomically, replacing any earlier file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and not path.is_symlink():
        try:
            if path.read_bytes() == data:
                return path
        except OSError:
            pass
        archive_previous(path)
    with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    try:
        os.replace(temporary, path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return path
