"""Trial identity markers (Harness² run-mark analogue): did this run finish, for this harness + inputs?

Completion is recorded only after the runner returned; the marker fingerprints the harness tree and
optional task inputs so a result from a different configuration is never reused. Score is never
stored in the marker.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

MARK = ".harness_complete"
VERSION = 1


def _ignored(p: Path) -> bool:
    return "__pycache__" in p.parts or p.suffix == ".pyc" or p.name == ".DS_Store"


def fingerprint_tree(root: str | Path | None) -> str:
    if root is None:
        return "base"
    base = Path(root)
    if not base.is_file() and not base.is_dir():
        return "absent"
    h = hashlib.sha1()
    files = [base] if base.is_file() else sorted(p for p in base.rglob("*") if p.is_file())
    for p in files:
        if _ignored(p) or p.name == MARK:
            continue
        rel = p.name if base.is_file() else str(p.relative_to(base))
        h.update(rel.encode())
        h.update(b"\0")
        try:
            h.update(p.read_bytes())
        except OSError:
            h.update(b"<unreadable>")
        h.update(b"\0")
    return h.hexdigest()[:16]


def inputs_fingerprint(task_prompt: str, files_dir: str | Path | None = None) -> str:
    h = hashlib.sha1()
    h.update(b"prompt\0")
    h.update(str(task_prompt).encode())
    h.update(b"\0")
    root = Path(files_dir) if files_dir is not None else None
    if root is not None and root.is_dir():
        for p in sorted(root.rglob("*")):
            if not p.is_file() or _ignored(p):
                continue
            h.update(str(p.relative_to(root)).encode())
            h.update(b"\0")
            try:
                h.update(p.read_bytes())
            except OSError:
                h.update(b"<unreadable>")
            h.update(b"\0")
    return h.hexdigest()[:16]


def mark_complete(where: str | Path, *, run_id: str, harness_dir: str | Path | None = None,
                  harness_fp: str | None = None,
                  inputs: str | None = None, extra: dict[str, Any] | None = None) -> Path:
    d = Path(where)
    d.mkdir(parents=True, exist_ok=True)
    payload: dict[str, Any] = {
        "version": VERSION,
        "run_id": run_id,
        "at": time.time(),
        "harness": harness_fp if harness_fp is not None else fingerprint_tree(harness_dir),
        **(extra or {}),
    }
    if inputs is not None:
        payload["inputs"] = inputs
    tmp = d / f"{MARK}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    final = d / MARK
    os.replace(tmp, final)
    return final


def read_mark(where: str | Path) -> dict[str, Any] | None:
    try:
        return json.loads((Path(where) / MARK).read_text(encoding="utf-8"))
    except Exception:
        return None


def is_complete(where: str | Path, *, harness_dir: str | Path | None = None,
                match_harness: bool = True, inputs: str | None = None) -> bool:
    mark = read_mark(where)
    if not mark:
        return False
    if match_harness and mark.get("harness") != fingerprint_tree(harness_dir):
        return False
    if inputs is not None and mark.get("inputs") != inputs:
        return False
    return True
