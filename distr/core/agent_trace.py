"""Open Agent Trace append-only JSONL exporter for replayable, searchable run history."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

AGENT_TRACE_SCHEMA_VERSION = "1.0"


def _redact(text: str) -> str:
    raw = str(text or "")
    if not raw:
        return ""
    try:
        from distr.core.secret_redaction import redact_secrets

        return redact_secrets(raw)
    except Exception:
        return raw


def trace_log_path(project_folder: str | Path) -> Path:
    root = Path(project_folder).expanduser().resolve() / ".decisions" / "traces"
    root.mkdir(parents=True, exist_ok=True)
    return root / "agent_traces.jsonl"


def record_agent_trace(
    *,
    project_folder: str | Path,
    harness: str,
    model: str,
    prompt: str,
    success: bool,
    output: str = "",
    error: str = "",
    usage: dict[str, Any] | None = None,
    git_status_before: str = "",
    git_status_after: str = "",
    visual_receipts: list[dict[str, Any]] | None = None,
    action_timings: list[dict[str, Any]] | None = None,
    project_id: int | None = None,
    project_name: str = "",
    execution_session_id: int | None = None,
    run_id: int | None = None,
    ticket_id: int | None = None,
    origin: str = "",
) -> dict[str, Any] | None:
    """Append one redacted Agent Trace JSONL record for a completed harness run."""
    folder = str(project_folder or "").strip()
    if not folder or not Path(folder).expanduser().is_dir():
        return None
    record: dict[str, Any] = {
        "schema_version": AGENT_TRACE_SCHEMA_VERSION,
        "trace_id": f"tr_{uuid.uuid4().hex[:12]}",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "project_id": project_id,
        "project_name": project_name,
        "harness": str(harness or "").strip(),
        "model": str(model or "").strip(),
        "origin": str(origin or "").strip(),
        "execution_session_id": execution_session_id,
        "run_id": run_id,
        "ticket_id": ticket_id,
        "prompt": _redact(prompt)[:8000],
        "outcome": "completed" if success else "failed",
        "output_preview": _redact(output)[:4000],
        "error": _redact(error)[:2000],
        "usage": dict(usage or {}),
        "git_status_before": git_status_before[:2000],
        "git_status_after": git_status_after[:2000],
        "visual_receipts": list(visual_receipts or []),
        "action_timings": list(action_timings or []),
    }
    try:
        path = trace_log_path(folder)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        return record
    except Exception as exc:
        logger.debug("record_agent_trace failed: %s", exc)
        return None


def load_agent_traces(
    project_folder: str | Path,
    *,
    limit: int = 50,
    harness: str | None = None,
) -> list[dict[str, Any]]:
    """Read the newest Agent Trace records from a project's append-only trace log."""
    path = Path(project_folder).expanduser().resolve() / ".decisions" / "traces" / "agent_traces.jsonl"
    if not path.is_file():
        return []
    wanted_harness = (harness or "").strip().lower()
    rows: list[dict[str, Any]] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(entry, dict):
                continue
            if wanted_harness and str(entry.get("harness") or "").strip().lower() != wanted_harness:
                continue
            rows.append(entry)
    except Exception as exc:
        logger.debug("load_agent_traces failed: %s", exc)
        return []
    return rows[-max(1, int(limit)) :]
