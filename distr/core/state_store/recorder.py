"""Run recorder: snapshots at run boundaries + an ordered, hash-linked event log.

Wraps a real workflow run with ``run_recorder(root)``; tool calls captured by the single
middleware call path (``capture_tool_call``), file mutations and verify steps recorded
explicitly. A finished run writes ``run.json`` and appends to the runs index.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from .cas import get_bytes, put_bytes, put_json, snapshot_workspace, state_dir

_CURRENT: ContextVar["RunRecorder | None"] = ContextVar("decisions_state_run_recorder", default=None)


class RunNotFound(RuntimeError):
    """No recorded run with that id exists in the state store."""


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _runs_root() -> Path:
    path = state_dir() / "runs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _run_dir(run_id: str) -> Path:
    return _runs_root() / run_id


def _index_path() -> Path:
    return state_dir() / "runs_index.jsonl"


def current_recorder() -> "RunRecorder | None":
    return _CURRENT.get()


def capture_tool_call(tool: str, args: Any, result: Any, *, ok: bool | None = None,
                      duration_ms: float = 0.0, retries: int = 0) -> None:
    """Middleware hook: record a tool call on the active recorder (no-op otherwise)."""
    recorder = _CURRENT.get()
    if recorder is None:
        return
    try:
        recorder.record_tool_call(tool, args, result, ok=ok, duration_ms=duration_ms, retries=retries)
    except Exception:
        pass


class RunRecorder:
    def __init__(self, root: str | Path, *, run_id: str | None = None, kind: str = "workflow",
                 metadata: dict[str, Any] | None = None, capture_start: bool = True) -> None:
        self.root = Path(root).expanduser().resolve()
        self.run_id = run_id or f"run-{uuid.uuid4().hex[:12]}"
        self.kind = str(kind)
        self.metadata = dict(metadata or {})
        self.run_dir = _run_dir(self.run_id)
        self.run_dir.mkdir(parents=True, exist_ok=True)
        self.events_path = self.run_dir / "events.jsonl"
        self.started_at = _now()
        self.start_manifest = snapshot_workspace(self.root) if capture_start else None
        self._seq = 0

    # ---------------------------------------------------------- events

    def _append(self, event: dict[str, Any]) -> dict[str, Any]:
        self._seq += 1
        row = {"seq": self._seq, "ts": _now(), **event}
        with self.events_path.open("a", encoding="utf-8") as fh:
            fh.write(_canonical(row) + "\n")
        return row

    def record_tool_call(self, tool: str, args: Any, result: Any, *, ok: bool | None = None,
                         duration_ms: float = 0.0, retries: int = 0) -> dict[str, Any]:
        args_text = _canonical(args)
        result_text = _canonical(result)
        args_ref = put_bytes(args_text.encode("utf-8"))
        result_ref = put_bytes(result_text.encode("utf-8"))
        success = bool(ok) if ok is not None else not (isinstance(result, dict) and result.get("is_error"))
        return self._append({
            "type": "tool_call", "name": str(tool),
            "args_digest": _sha(args_text), "args_ref": args_ref,
            "result_digest": _sha(result_text), "result_ref": result_ref,
            "result_bytes": len(result_text.encode("utf-8")),
            "ok": success, "duration_ms": round(float(duration_ms or 0.0), 2), "retries": int(retries),
        })

    def call_tool(self, tool: str, args: Any, fn: Callable[[], Any]) -> Any:
        import time

        started = time.perf_counter()
        result = fn()
        self.record_tool_call(tool, args, result, duration_ms=(time.perf_counter() - started) * 1000.0)
        return result

    def write_file(self, rel_path: str, content: str) -> dict[str, Any]:
        """Write a file in the workspace and record the change (content stored in CAS)."""
        target = self.root / rel_path
        before = target.read_text(encoding="utf-8") if target.is_file() else None
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return self.record_file_change(rel_path, before, content)

    def record_file_change(self, rel_path: str, before: str | None, after: str | None) -> dict[str, Any]:
        before_sha = put_bytes(before.encode("utf-8")) if before is not None else None
        after_sha = put_bytes(after.encode("utf-8")) if after is not None else None
        return self._append({"type": "file_change", "path": str(rel_path),
                             "before_sha": before_sha, "after_sha": after_sha})

    def record_verify(self, command: Any, *, passed: bool, output: str = "", exit_code: int | None = None) -> dict[str, Any]:
        cmd = command.split() if isinstance(command, str) else list(command or [])
        output_text = str(output or "")
        output_ref = put_bytes(output_text.encode("utf-8"))
        return self._append({"type": "verify", "command": cmd, "passed": bool(passed),
                             "exit_code": exit_code, "output_sha": _sha(output_text),
                             "output_ref": output_ref})

    # ---------------------------------------------------------- finish

    def finish(self, *, status: str = "completed", metadata: dict[str, Any] | None = None) -> dict[str, Any]:
        end_manifest = snapshot_workspace(self.root)
        events = self.events()
        record = {
            "schema": 1,
            "run_id": self.run_id,
            "root": str(self.root),
            "kind": self.kind,
            "status": str(status),
            "started_at": self.started_at,
            "finished_at": _now(),
            "metadata": {**self.metadata, **(metadata or {})},
            "start_manifest": self.start_manifest,
            "end_manifest": end_manifest,
            "start_tree_digest": (self.start_manifest or {}).get("tree_digest"),
            "end_tree_digest": end_manifest.get("tree_digest"),
            "events": len(events),
            "tool_calls": sum(1 for e in events if e.get("type") == "tool_call"),
            "file_changes": sum(1 for e in events if e.get("type") == "file_change"),
            "verifies": sum(1 for e in events if e.get("type") == "verify"),
        }
        manifest_sha, _d = put_json(record)
        record["run_manifest_sha"] = manifest_sha
        (_run_dir(self.run_id) / "run.json").write_text(json.dumps(record, indent=2, default=str) + "\n",
                                                       encoding="utf-8")
        with _index_path().open("a", encoding="utf-8") as fh:
            fh.write(_canonical({
                "run_id": self.run_id, "kind": self.kind, "status": record["status"],
                "root": record["root"], "started_at": record["started_at"],
                "finished_at": record["finished_at"], "tool_calls": record["tool_calls"],
                "events": record["events"], "end_tree_digest": record["end_tree_digest"],
            }) + "\n")
        return record

    def events(self) -> list[dict[str, Any]]:
        if not self.events_path.is_file():
            return []
        rows: list[dict[str, Any]] = []
        for line in self.events_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                rows.append(row)
        return rows


@contextmanager
def run_recorder(root: str | Path, *, kind: str = "workflow", metadata: dict[str, Any] | None = None,
                 run_id: str | None = None):
    recorder = RunRecorder(root, run_id=run_id, kind=kind, metadata=metadata)
    token = _CURRENT.set(recorder)
    try:
        yield recorder
    finally:
        _CURRENT.reset(token)


def load_run(run_id: str) -> dict[str, Any]:
    path = _run_dir(str(run_id)) / "run.json"
    if not path.is_file():
        raise RunNotFound(f"run {run_id!r} not found in state store {state_dir()}")
    run = json.loads(path.read_text(encoding="utf-8"))
    events: list[dict[str, Any]] = []
    events_path = _run_dir(str(run_id)) / "events.jsonl"
    if events_path.is_file():
        for line in events_path.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                events.append(row)
    run["events_list"] = events
    run["run_dir"] = str(_run_dir(str(run_id)))
    return run


def list_runs(*, limit: int = 50) -> list[dict[str, Any]]:
    path = _index_path()
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows[-max(1, int(limit)):]
