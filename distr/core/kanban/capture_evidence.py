"""Observe real command completions and image captures, without worker attestations."""
import hashlib
import io
import json
from pathlib import Path
import re
import subprocess
import sys
from datetime import datetime, timezone

from distr.core.db import get_session
from distr.core.db.kanban import ProjectExecutionSession, ProjectExecutionEvent
from distr.core.db.projects import Project
from distr.core.secret_redaction import redact_stop_report
from .canonical_launch import read_canonical_launch
from .validation import ticket_evidence_dir


def observed_at():
    return datetime.now(timezone.utc).isoformat()


def active_execution_session():
    manager = sys.modules.get("distr.core.chat_manager")
    bound = manager._active_chat_turn.get() if manager is not None else None
    if not bound:
        return None
    with get_session() as db:
        matching = []
        for row in db.query(ProjectExecutionSession).filter_by(status="running"):
            scope = json.loads(row.input_packet or "{}")
            if (scope.get("chat_id"), scope.get("turn_id")) == tuple(bound) and scope.get("canonical_launch"):
                matching.append(row.id)
        return matching[0] if len(matching) == 1 else None


def _scope(db, identity, root=None):
    row = db.get(ProjectExecutionSession, identity)
    if row is None or row.status != "running" or row.completed_at is not None:
        raise ValueError("Capture provenance requires its actual running execution.")
    captured = read_canonical_launch(db, identity)
    project = db.get(Project, row.project_id)
    expected = Path(captured.get("execution_root") or project.folder_location).resolve(strict=True)
    if root is not None and Path(root).resolve(strict=True) != expected:
        raise ValueError("The process root differs from the captured execution repository.")
    environments = captured["contract"].get("environments")
    if not isinstance(environments, list) or len(environments) != 1 or not isinstance(environments[0], str):
        raise ValueError("Capture provenance needs one unambiguous captured environment.")
    environment = environments[0]
    if re.search(r"\b(?:prod|production|live)\b", environment, re.I):
        raise ValueError("Visual build provenance requires an explicitly nonproduction environment.")
    kinds = captured["contract"].get("environment_kinds") or {}
    kind = kinds.get(environment) or {"dev": "dev", "local": "dev", "staging": "staging"}.get(environment)
    if kind not in {"dev", "staging"}:
        raise ValueError("Capture provenance cannot infer a development/staging environment.")
    result = subprocess.run(["git", "--no-optional-locks", "-C", str(expected), "rev-parse", "HEAD"],
                            capture_output=True, check=True, text=True, timeout=10)
    commit = result.stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit):
        raise ValueError("The capture repository HEAD is unavailable.")
    status = subprocess.run(["git", "--no-optional-locks", "-C", str(expected), "status", "--porcelain", "--untracked-files=all"],
                            capture_output=True, check=True, text=True, timeout=10)
    return row, {"commit": commit, "environment": environment, "environment_kind": kind,
                 "environment_source": "captured_contract", "commit_source": "execution_repository_head",
                 "clean_candidate": not bool(status.stdout.strip())}


def process_start_commit(identity, root):
    if not identity:
        return None
    with get_session() as db:
        scope = _scope(db, identity, root)[1]
        return {"commit": scope["commit"], "clean_candidate_before": scope["clean_candidate"]}


def _immutable(directory, prefix, raw, suffix):
    directory.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(raw).hexdigest()
    path = directory / f"{prefix}-{digest}.{suffix}"
    try:
        with path.open("xb") as output:
            output.write(raw)
    except FileExistsError:
        if path.is_symlink() or path.read_bytes() != raw:
            raise ValueError("The observed evidence artifact changed outside its producer.")
    return {"file": path.name, "sha256": digest}


def record_process_completion(identity, *, root, command, result, started_at_utc, completed_at_utc, started_commit,
                              verification_snapshot=None):
    if not identity:
        return None
    if redact_stop_report(command) != command:
        raise ValueError("Commands containing sensitive values cannot become verification receipts.")
    if type(result.returncode) is not int:
        raise ValueError("The verification process has no actual exit code.")
    with get_session() as db:
        row, scope = _scope(db, identity, root)
        before = started_commit if isinstance(started_commit, dict) else {"commit": started_commit}
        if before.get("commit") != scope["commit"]:
            raise ValueError("The candidate HEAD changed while verification was running.")
        directory = ticket_evidence_dir(row.ticket_id)
        stdout, stderr = str(result.stdout or ""), str(result.stderr or "")
        payload = {**scope, "source": "project_tool", "command": command, "exit_code": result.returncode,
                   "clean_candidate_before": before.get("clean_candidate_before") is True,
                   "clean_candidate_after": scope["clean_candidate"],
                   "started_at_utc": started_at_utc, "completed_at_utc": completed_at_utc,
                   "stdout_sha256": hashlib.sha256(stdout.encode()).hexdigest(),
                   "stderr_sha256": hashlib.sha256(stderr.encode()).hexdigest(),
                   "output": _immutable(directory, "process-stdout", redact_stop_report(stdout).encode(), "txt"),
                   "stderr": _immutable(directory, "process-stderr", redact_stop_report(stderr).encode(), "txt")}
        if verification_snapshot is not None:
            payload["verification_snapshot"] = verification_snapshot
        event = ProjectExecutionEvent(session_id=row.id, event_type="verification_process_completed",
                                      status="completed" if result.returncode == 0 else "failed",
                                      message="Observed project verification process completion.", payload=json.dumps(payload))
        db.add(event)
        db.flush()
        identity = event.id
        db.commit()
        return identity


def record_capture(identity, image_path, *, source, captured_at_utc):
    if not identity:
        return None
    if source not in {"browser_bridge", "screenshot_analyzer"}:
        raise ValueError("Capture provenance requires an application capture boundary.")
    image_path = Path(image_path)
    with image_path.open("rb") as stream:
        raw = stream.read(32 * 1024 * 1024 + 1)
    if len(raw) > 32 * 1024 * 1024:
        raise ValueError("The captured image exceeds its evidence size bound.")
    from PIL import Image
    with Image.open(io.BytesIO(raw)) as image:
        width, height, format = image.width, image.height, image.format
        image.verify()
    if format not in {"PNG", "JPEG"}:
        raise ValueError("Visual evidence must be an actual PNG or JPEG capture.")
    with get_session() as db:
        row, scope = _scope(db, identity)
        if not scope["clean_candidate"]:
            raise ValueError("Visual capture cannot prove a committed build from a dirty candidate tree.")
        preceding = None
        for event in db.query(ProjectExecutionEvent).filter_by(
            session_id=row.id, event_type="verification_process_completed", status="completed",
        ).order_by(ProjectExecutionEvent.id.desc()):
            process = json.loads(event.payload or "{}")
            if (process.get("exit_code") == 0 and process.get("clean_candidate_before") is True and
                    process.get("clean_candidate_after") is True and not process.get("verification_snapshot") and
                    all(process.get(key) == scope[key] for key in ("commit", "environment", "environment_kind"))
                    and process.get("completed_at_utc", "") <= captured_at_utc):
                preceding = event.id
                break
        if preceding is None:
            raise ValueError("Visual capture has no preceding actual successful verification process for this build.")
        artifact = _immutable(ticket_evidence_dir(row.ticket_id), "captured-image", raw, "png" if format == "PNG" else "jpg")
        payload = {**scope, "source": source, "image": artifact, "width": width, "height": height,
                   "captured_at_utc": captured_at_utc, "process_event_id": preceding}
        event = ProjectExecutionEvent(session_id=row.id, event_type="visual_capture_completed", status="completed",
                                      message="Observed visual capture after successful verification.", payload=json.dumps(payload))
        db.add(event)
        db.flush()
        identity = event.id
        db.commit()
        return {"capture_event_id": identity, **payload}


def record_active_capture(image_path, *, source):
    return record_capture(active_execution_session(), image_path, source=source, captured_at_utc=observed_at())
