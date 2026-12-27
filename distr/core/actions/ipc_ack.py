"""Lightweight cross-process request/ACK helper for action tools.

Because the agent subprocess communicates with the Qt main process over a
one-way multiprocessing Queue, tools previously fired-and-forgot events and
reported success blindly. This helper writes a tiny atomic JSON file in a
per-user temp directory keyed by request_id so the main process can send back
a real synchronous ACK (ok/error/state) within a short timeout.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import time
import uuid
from typing import Any

_ACK_DIR = Path(tempfile.gettempdir()) / f"decisions_action_acks_{os.getuid()}"


def new_ack_id() -> str:
    return uuid.uuid4().hex


def _ack_path(ack_id: str) -> Path:
    safe = "".join(ch for ch in str(ack_id or "") if ch.isalnum())
    return _ACK_DIR / f"{safe}.json"


def write_ack(ack_id: str | None, payload: dict[str, Any]) -> None:
    """Write an ACK response from the main process for a waiting tool."""
    if not ack_id:
        return
    try:
        _ACK_DIR.mkdir(parents=True, exist_ok=True)
        target = _ack_path(ack_id)
        tmp = target.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload), encoding="utf-8")
        os.replace(tmp, target)
    except Exception:
        pass


def wait_for_ack(ack_id: str, *, timeout_s: float = 1.5, poll_s: float = 0.03) -> dict[str, Any] | None:
    """Poll for an ACK file up to timeout_s seconds, removing it once read."""
    target = _ack_path(ack_id)
    deadline = time.monotonic() + max(0.05, float(timeout_s))
    while time.monotonic() < deadline:
        if target.is_file():
            try:
                data = json.loads(target.read_text(encoding="utf-8"))
                target.unlink(missing_ok=True)
                return data if isinstance(data, dict) else None
            except Exception:
                pass
        time.sleep(poll_s)
    return None
