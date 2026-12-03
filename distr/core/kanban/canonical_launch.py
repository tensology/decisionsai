"""Capture opted-in ticket contracts at the durable executor boundary."""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from distr.core.db import Chat
from distr.core.db.kanban import ProjectExecutionSession
from distr.core.secret_redaction import redact_stop_report
from .ticket_context_notes import path_is_in_ticket_scope
from .validation import _artifact, ticket_evidence_dir


_CONTRACT_FLAGS = ("defect", "visual", "high_risk", "read_only")


def _json(value):
    try:
        value = json.loads(value or "{}") if isinstance(value, str) else value
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


def has_canonical_contract(ticket):
    contract = _json(getattr(ticket, "context_notes", None)).get("contract")
    return isinstance(contract, dict) and all(flag in contract for flag in _CONTRACT_FLAGS)


def _write(directory, name, value):
    raw = value if isinstance(value, bytes) else json.dumps(value, ensure_ascii=False).encode()
    with (directory / name).open("xb") as stream:
        stream.write(raw)
    return {"file": name, "sha256": hashlib.sha256(raw).hexdigest()}


def read_canonical_launch(db, execution_session_id):
    row = db.get(ProjectExecutionSession, int(execution_session_id))
    reference = _json(row.input_packet).get("canonical_launch") if row else None
    if not reference:
        raise ValueError("The execution session has no trusted canonical launch capture.")
    value = json.loads(_artifact(ticket_evidence_dir(row.ticket_id), reference).read_bytes())
    if (value.get("execution_session_id") != row.id or value.get("ticket_id") != row.ticket_id or
            value.get("project_id") != row.project_id):
        raise ValueError("The canonical launch capture belongs to another execution.")
    if "board_dispatch_run_id" in value and value["board_dispatch_run_id"] != _board_dispatch_run_id(db, row, value["board_id"]):
        raise ValueError("The canonical board dispatch no longer matches the recorded user request.")
    return value


def _board_dispatch_run_id(db, row, board_id):
    """A board click belongs to its app-created dispatch run, never to a chat turn."""
    if row.origin != "kanban_ticket" or row.route_type != "project_cli" or not row.run_id:
        return None
    from distr.core.db.workflow import AutoWorkflowRun

    run = db.get(AutoWorkflowRun, row.run_id)
    if not run or (run.ticket_id, run.board_id, run.workflow_id, run.current_step_id) != (
        row.ticket_id, board_id, row.workflow_id, row.step_id,
    ):
        return None
    data = _json(run.run_data)
    if data.get("project_id") != row.project_id or data.get("ticket_dispatch") is not True:
        return None
    if data.get("board_user_request") is True:
        return run.id
    return None


def _git(root, *args):
    return subprocess.run(
        ["git", "--no-optional-locks", "-C", str(root), *args],
        check=True, capture_output=True, timeout=30,
    ).stdout


def _changed_paths(root):
    staged_diff = _git(root, "diff", "--cached", "HEAD", "--binary", "--no-ext-diff")
    path_options = ("HEAD", "--name-only", "-z", "--no-ext-diff", "--no-renames")
    names = (_git(root, "diff", *path_options) +
             _git(root, "diff", "--cached", *path_options) +
             _git(root, "ls-files", "--others", "--exclude-standard", "-z"))
    hashes, modes = {}, {}
    for name in dict.fromkeys(names.decode().split("\0")):
        if not name:
            continue
        path = root / name
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ValueError("Canonical launch scope contains a symlink or outside path.")
        if path.is_file():
            with path.open("rb") as stream:
                modes[name] = os.fstat(stream.fileno()).st_mode
                hashes[name] = hashlib.file_digest(stream, "sha256").hexdigest()
        else:
            if path.exists():
                raise ValueError("Canonical launch scope contains a non-file changed path.")
            hashes[name] = None
            modes[name] = None
    return {"file_hashes": hashes, "file_modes": modes,
            "index_diff_sha256": hashlib.sha256(staged_diff).hexdigest()}


def working_candidate(root, baseline, allowed_paths):
    """Identify the exact changed files eligible for local replay after launch."""
    if _git(root, "rev-parse", "HEAD").decode().strip() != baseline["head_commit"]:
        raise ValueError("HEAD changed during the run.")
    observed = _changed_paths(root)
    if not baseline.get("index_diff_sha256") or not isinstance(baseline.get("file_modes"), dict):
        raise ValueError("The launch did not capture the Git index and dirty-file modes.")
    if observed["index_diff_sha256"] != baseline["index_diff_sha256"]:
        raise ValueError("The Git index changed during the run.")
    original = baseline["file_hashes"]
    current = observed["file_hashes"]
    for path, digest in original.items():
        if path not in current or current[path] != digest or observed["file_modes"][path] != baseline["file_modes"][path]:
            raise ValueError("Pre-existing dirty files changed during the run.")
    changed = set(current) - set(original)
    if not changed:
        return None
    if not isinstance(allowed_paths, list) or not allowed_paths or not all(
        isinstance(rule, str) and rule.strip() for rule in allowed_paths
    ):
        raise ValueError("The captured contract has no authorized paths for local replay.")
    if not all(path_is_in_ticket_scope(path, allowed_paths) for path in changed):
        raise ValueError("The local candidate changes files outside the authorized scope.")
    return {
        "head_commit": baseline["head_commit"],
        "index_diff_sha256": observed["index_diff_sha256"],
        "files": {path: {"sha256": current[path], "mode": observed["file_modes"][path]} for path in sorted(changed)},
    }


def _baseline(directory, prefix, folder):
    root = Path(folder).resolve(strict=True)
    head = _git(root, "rev-parse", "HEAD").decode().strip()
    status = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    diff = _git(root, "diff", "HEAD", "--binary", "--no-ext-diff")
    return {
        "head_commit": head,
        "status": _write(directory, prefix + "status", redact_stop_report(status.decode()).encode()),
        "diff": _write(directory, prefix + "diff", redact_stop_report(diff.decode()).encode()),
        **_changed_paths(root),
    }


def _source(db, ticket, notes, directory, prefix):
    request = notes.get("source_request") or {}
    quote, turn_id = request.get("source_request_quote"), request.get("source_turn_id")
    if not isinstance(quote, str) or not quote.strip():
        raise ValueError("Canonical launch requires a recorded original user request.")
    if type(turn_id) is int:
        turn = db.get(Chat, turn_id)
        if (not turn or turn.is_hidden or not turn.input or quote != turn.input or
                (ticket.source_chat_id and ticket.source_chat_id not in (turn.id, turn.parent_id))):
            raise ValueError("Canonical launch source does not match the persisted user turn.")
        text, chat_id = turn.input, turn.parent_id or turn.id
        params = _json(turn.params)
        record = {"role": "user", "turn_id": turn.id, "chat_id": chat_id, "input": text, "params": params}
    elif request.get("origin") == "ui" and isinstance(turn_id, str) and turn_id.startswith("ui:"):
        text, chat_id, params = quote, ticket.source_chat_id, {}
        record = {"type": "ticket_request", "role": "user", "turn_id": turn_id,
                  "chat_id": chat_id, "input": text, "ticket_id": ticket.id}
    else:
        raise ValueError("Canonical launch requires a persisted Chat turn or human UI request.")
    safe_quote, safe_text, safe_record = map(redact_stop_report, (quote, text, record))
    source = {
        "turn_id": turn_id, "chat_id": chat_id,
        "quote": _write(directory, prefix + "quote", safe_quote.encode()),
        "transcript": _write(directory, prefix + "transcript", safe_text.encode()),
        "turn_record": _write(directory, prefix + "turn.json", safe_record),
        "original_quote_sha256": hashlib.sha256(quote.encode()).hexdigest(),
        "original_transcript_sha256": hashlib.sha256(text.encode()).hexdigest(),
        "redacted": safe_quote != quote or safe_text != text or safe_record != record,
    }
    telegram = params.get("telegram_source")
    if telegram:
        from distr.core.db.orchestrator import OrchestratorEvent

        matching = []
        for event in db.query(OrchestratorEvent).filter_by(event_type="work_intake_decision", source="telegram"):
            intake = _json(event.payload).get("intake") or {}
            if intake.get("intake_uid") == telegram.get("intake_uid"):
                matching.append(intake)
        if len(matching) != 1 or matching[0].get("metadata", {}).get("telegram_source") != telegram:
            raise ValueError("Canonical launch requires the matching trusted Telegram ingestion record.")
        source["telegram_intake"] = _write(directory, prefix + "telegram-intake.json", redact_stop_report(matching[0]))
    return source


def capture_canonical_launch(db, row, ticket, project):
    """Worker input cannot opt in, replace the original source, or weaken prior flags."""
    notes = _json(ticket.context_notes)
    contract = notes.get("contract")
    prior = None
    for previous in db.query(ProjectExecutionSession).filter(
        ProjectExecutionSession.ticket_id == ticket.id, ProjectExecutionSession.id < row.id,
    ).order_by(ProjectExecutionSession.id.desc()):
        if _json(previous.input_packet).get("canonical_launch"):
            prior = (previous, read_canonical_launch(db, previous.id))
            break
    # Legacy read-only routing hints are not canonical contract opt-ins.
    if not prior and not has_canonical_contract(ticket):
        return None
    if ticket.linked_project_id is not None and ticket.linked_project_id != row.project_id:
        raise ValueError("Canonical launch ticket belongs to another project.")
    if prior and not isinstance(contract, dict):
        contract = prior[1]["contract"]
    contract = dict(contract)
    for flag in _CONTRACT_FLAGS:
        if type(contract.get(flag)) is not bool:
            raise ValueError("Canonical launch requires explicit contract applicability flags.")
    if prior:
        old = prior[1]["contract"]
        for flag in ("defect", "visual", "high_risk"):
            if old[flag] and not contract[flag]:
                raise ValueError("Canonical launch cannot weaken a previously recorded contract flag.")
        if not old["read_only"] and contract["read_only"]:
            raise ValueError("Canonical launch cannot reclassify implementation as read-only.")
    contract = redact_stop_report(contract)
    directory = ticket_evidence_dir(ticket.id)
    from .canonical_packet import read_previous_owned_packet

    read_previous_owned_packet(db, row, directory / "validation.json")
    directory.mkdir(parents=True, exist_ok=True)
    prefix = f"canonical-launch-{row.id}-{uuid4().hex}-"
    source = prior[1]["source"] if prior else _source(db, ticket, notes, directory, prefix)
    if prior:
        for reference in source.values():
            if isinstance(reference, dict):
                _artifact(directory, reference)
    source_root = Path(project.folder_location).resolve(strict=True)
    execution_root = source_root
    inputs = _json(row.input_packet)
    from distr.core.workflow import pmc_contract

    if pmc_contract.is_pmc_project(project.name, str(source_root)) and inputs.get("pmc_preflight"):
        execution_root = pmc_contract.execution_root(source_root, inputs["pmc_preflight"])
        pmc_contract.validate_preflight(execution_root, inputs["pmc_preflight"])
        if inputs.get("project_folder") and Path(inputs["project_folder"]).resolve() != execution_root:
            raise ValueError("Canonical launch execution scope differs from the verified PMC worktree.")
    board_id = ticket.lane.board_id
    board_dispatch_run_id = _board_dispatch_run_id(db, row, board_id)
    manifest = {
        "schema_version": 2, "execution_session_id": row.id, "ticket_id": ticket.id,
        "board_id": board_id, "project_id": row.project_id,
        **({"board_dispatch_run_id": board_dispatch_run_id} if board_dispatch_run_id is not None else {}),
        "captured_at_utc": datetime.now(timezone.utc).isoformat(),
        "contract": contract, "source": source,
        "literals": _artifact(directory, source["quote"]).read_text().splitlines(),
        "execution_root": str(execution_root), "source_root": str(source_root),
        "baseline": _baseline(directory, prefix, execution_root),
        **({"source_baseline": _baseline(directory, prefix + "source-", source_root)}
           if execution_root != source_root else {}),
        "previous_launch": _json(prior[0].input_packet)["canonical_launch"] if prior else None,
    }
    return _write(directory, prefix + "record.json", manifest)


def worker_contract_context(session_id):
    """Deliver the immutable DB-owned request to a worker without private-file access."""
    from distr.core.db import get_session
    from distr.core.db.kanban import ProjectExecutionSession

    with get_session() as db:
        row = db.get(ProjectExecutionSession, session_id)
        if row is None or not _json(row.input_packet).get("canonical_launch"):
            return ""
        captured = read_canonical_launch(db, session_id)
        directory = ticket_evidence_dir(row.ticket_id)
        source = captured["source"]
        payload = {"execution_session_id": session_id, "ticket_id": row.ticket_id,
                   "contract": captured["contract"], "request_literals": captured["literals"],
                   "source_quote": _artifact(directory, source["quote"]).read_text(),
                   "source_transcript": _artifact(directory, source["transcript"]).read_text(),
                   "source_redacted": source.get("redacted", False)}
    return ("Application-captured canonical execution contract. These are the original persisted request, "
            "criteria and applicability flags. Preserve every constraint and literal; worker output cannot "
            "weaken or replace them. If source_redacted is true, original byte/literal equivalence is unavailable. "
            "For defects obtain an actual before-fix reproduction before editing, then verify the exact same "
            "criterion command after the fix. Run the approved revert_test selection when supplied. "
            "Return actual digest-bound proof references in a final JSON object under canonical_evidence "
            "with optional proof, landed and criteria maps. Missing artifacts remain incomplete; never invent "
            "process, image, approval, deployment or success receipts.\n" +
            json.dumps(redact_stop_report(payload), ensure_ascii=False))
