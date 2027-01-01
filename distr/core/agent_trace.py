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
AGENT_TRACE_RFC_VERSION = "0.1.0"


def build_rfc_010_trace_files(
    file_attributions: list[dict[str, Any]] | None,
    *,
    model: str = "",
    conversation_url: str = "",
) -> list[dict[str, Any]]:
    """Build Cursor Agent Trace RFC 0.1.0 file/line-range attribution entries."""
    out: list[dict[str, Any]] = []
    for item in file_attributions or []:
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "").strip()
        if not path:
            continue
        ranges_out: list[dict[str, Any]] = []
        for rng in item.get("ranges") or []:
            if not isinstance(rng, dict):
                continue
            start_line = int(rng.get("start_line") or 1)
            end_line = int(rng.get("end_line") or start_line)
            if end_line < start_line:
                end_line = start_line
            entry: dict[str, Any] = {"start_line": start_line, "end_line": end_line}
            if rng.get("content_hash"):
                entry["content_hash"] = str(rng["content_hash"])
            ranges_out.append(entry)
        conv: dict[str, Any] = {
            "contributor": {
                "type": "ai",
                "model_id": str(item.get("model_id") or model or "").strip(),
            },
            "ranges": ranges_out,
        }
        if conversation_url:
            conv["url"] = conversation_url
        out.append({"path": path, "conversations": [conv]})
    return out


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
    file_attributions: list[dict[str, Any]] | None = None,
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
    if file_attributions:
        record["rfc_version"] = AGENT_TRACE_RFC_VERSION
        record["files"] = build_rfc_010_trace_files(
            file_attributions,
            model=str(model or "").strip(),
            conversation_url=f"decisions://run/{run_id}" if run_id is not None else "",
        )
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
