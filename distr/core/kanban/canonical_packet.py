"""Application-owned canonical packets populated from observed execution state."""
import hashlib
import json
import os
import subprocess
from datetime import timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from types import SimpleNamespace

from distr.core.db.kanban import KanbanLane, KanbanTicket, KanbanTicketLaneHistory, ProjectExecutionEvent, ProjectExecutionSession
from distr.core.db.time import utc_now_naive
from distr.core.db.workflow import DevelopmentTimeEntry, DevelopmentWorkItem
from distr.core.secret_redaction import redact_stop_report
from . import validation
from .canonical_launch import read_canonical_launch, working_candidate


def _json(value):
    return json.loads(value or "{}")


def result_evidence(raw):
    """Retain structured artifact references; refresh verifies every claimed proof."""
    from distr.core.secret_redaction import redact_stop_report

    def field(name):
        return raw.get(name) if isinstance(raw, dict) else getattr(raw, name, None)
    evidence = field("canonical_evidence")
    if evidence is None and isinstance(field("evidence"), dict):
        evidence = field("evidence").get("canonical_evidence")
    if evidence is None:
        try:
            output = json.loads(field("output") or "{}")
            evidence = output.get("canonical_evidence") if isinstance(output, dict) else None
        except (ValueError, TypeError):
            pass
    return {"canonical_evidence": redact_stop_report(evidence)} if isinstance(evidence, dict) else {}


def _stamp(value):
    return value.replace(tzinfo=timezone.utc).isoformat() if value else None


def _artifact(directory, label, value):
    raw = value if isinstance(value, bytes) else json.dumps(redact_stop_report(value), ensure_ascii=False).encode()
    digest = hashlib.sha256(raw).hexdigest()
    path = directory / f"packet-{label}-{digest}.json"
    try:
        with path.open("xb") as stream:
            stream.write(raw)
    except FileExistsError:
        if path.is_symlink() or path.read_bytes() != raw:
            raise ValueError("The canonical packet artifact changed outside the runtime.")
    return {"file": path.name, "sha256": digest}


def _literal_check(directory, packet):
    from scripts.enforce_2_literals import check

    if packet["source"].get("redacted"):
        return
    lines = [line for line in packet["contract"]["request_literals"] if line]
    reference = _artifact(directory, "literals-input", "\n".join(lines).encode())
    code, fields = check(SimpleNamespace(
        literals_file=validation._artifact(directory, reference),
        quote_file=validation._artifact(directory, packet["source"]["quote"]),
        transcript=validation._artifact(directory, packet["source"]["transcript"])))
    packet["contract"]["literal_check"] = _artifact(directory, "literals", {
        "check": "literals", "result": ("pass", "fail", "blocked")[code],
        "timestamp_utc": _stamp(utc_now_naive()), **fields})


def _ingest_results(db, directory, packet, row, blockers):
    evidence = _json(row.output_packet).get("canonical_evidence") or {}
    if not isinstance(evidence, dict):
        blockers.append("Structured execution evidence must be an object.")
        return {}

    def references(value):
        if isinstance(value, dict):
            if "file" in value or "sha256" in value:
                validation._artifact(directory, value)
            else:
                for child in value.values():
                    references(child)
        elif isinstance(value, list):
            for child in value:
                references(child)

    for section, keys in {
        "proof": {"backups", "captures", "before_reproduction", "after_reproduction", "revert_check"},
        "landed": {"ancestry", "environment_reads", "reconciliation", "drift_found", "actions"},
    }.items():
        incoming = evidence.get(section) or {}
        if not isinstance(incoming, dict):
            blockers.append(f"Structured {section} evidence must be an object.")
            continue
        for key in keys & incoming.keys():
            try:
                references(incoming[key])
                packet[section][key] = incoming[key]
            except (ValueError, OSError, TypeError):
                blockers.append(f"The supplied {section}.{key} artifact is missing or changed.")
    criteria = {}
    received = evidence.get("criteria") or {}
    if not isinstance(received, dict):
        blockers.append("Structured criterion evidence must be an object.")
        received = {}
    for identity, reference in received.items():
        try:
            expected = packet["contract"]["criteria"][identity]
            receipt = validation._receipt(directory, reference, "criterion", require_pass=False)
            validation._artifact(directory, receipt.get("output"))
            if (receipt.get("criterion_id") != identity or receipt.get("command") != expected["command"] or
                    receipt.get("head_commit") != packet["head_commit"] or
                    type(receipt.get("exit_code")) is not int or
                    (receipt.get("result") == "pass") != (receipt["exit_code"] == 0)):
                raise ValueError
            process = db.get(ProjectExecutionEvent, receipt.get("process_event_id")) if type(receipt.get("process_event_id")) is int else None
            observed = _json(process.payload) if process else {}
            if (process is None or process.session_id != row.id or process.event_type != "verification_process_completed" or
                    observed.get("source") != "project_tool" or observed.get("commit") != packet["head_commit"] or
                    observed.get("command") != expected["command"] or observed.get("exit_code") != receipt["exit_code"] or
                    observed.get("output") != receipt["output"] or observed.get("completed_at_utc") != receipt["timestamp_utc"]):
                raise ValueError
            criteria[identity] = {"reference": reference, "receipt": receipt}
        except (ValueError, OSError, KeyError, TypeError):
            blockers.append("A criterion result does not match its exact command, candidate or captured output.")
    captures, observed_capture = [], False
    for event in db.query(ProjectExecutionEvent).filter_by(session_id=row.id).order_by(ProjectExecutionEvent.id):
        if event.event_type not in {"visual_capture_completed", "verification_process_completed"}:
            continue
        try:
            observed = _json(event.payload)
            if event.event_type == "visual_capture_completed":
                if observed.get("source") not in {"browser_bridge", "screenshot_analyzer"}:
                    raise ValueError
                observed_capture = True
                validation._artifact(directory, observed.get("image"))
                if observed.get("commit") == packet["head_commit"]:
                    captures.append({**observed, "capture_event_id": event.id, "comparison": observed["environment"]})
            elif observed.get("commit") == packet["head_commit"]:
                if observed.get("source") != "project_tool":
                    raise ValueError
                validation._artifact(directory, observed.get("output"))
                for identity, expected in packet["contract"].get("criteria", {}).items():
                    if observed.get("command") != expected["command"] or type(observed.get("exit_code")) is not int:
                        continue
                    receipt = {"check": "criterion", "criterion_id": identity, "command": observed["command"],
                               "head_commit": observed["commit"], "result": "pass" if observed["exit_code"] == 0 else "fail",
                               "exit_code": observed["exit_code"], "timestamp_utc": observed["completed_at_utc"],
                               "output": observed["output"], "process_event_id": event.id}
                    criteria[identity] = {"reference": _artifact(directory, "observed-criterion", receipt), "receipt": receipt}
        except (ValueError, OSError, KeyError, TypeError, AttributeError):
            blockers.append("Observed process or visual capture artifacts are unavailable or incomplete.")
    if observed_capture:
        packet["proof"]["captures"] = captures
    return criteria


def read_previous_owned_packet(db, row, path):
    """Return a replaceable packet while protecting legacy and owner-edited evidence."""
    if path.is_symlink():
        raise validation.CanonicalPacketConflict("The existing validation packet is a symlink.")
    if not path.exists():
        return None
    previous_raw = path.read_bytes()
    prior_sessions = db.query(ProjectExecutionSession).filter(
        ProjectExecutionSession.ticket_id == row.ticket_id, ProjectExecutionSession.id < row.id,
    ).order_by(ProjectExecutionSession.id.desc())
    for previous in prior_sessions:
        prior_owner = _json(previous.input_packet).get("canonical_packet")
        if (isinstance(prior_owner, dict) and prior_owner.get("session_id") == previous.id
                and prior_owner.get("file") == "validation.json"):
            break
    else:
        from .legacy_packet_recovery import read_legacy_packet_recovery

        recovery = read_legacy_packet_recovery(db, db.get(KanbanTicket, row.ticket_id), row.project_id, path, previous_raw)
        if recovery:
            return None, previous_raw, recovery
        raise validation.CanonicalPacketConflict("The existing validation packet has no authenticated execution owner.")
    if (previous.completed_at is None
            or previous.status not in {"failed", "blocked", "cancelled", "interrupted", "completed"}):
        raise validation.CanonicalPacketConflict("The existing validation packet belongs to an active execution.")
    if prior_owner.get("sha256") != hashlib.sha256(previous_raw).hexdigest():
        raise validation.CanonicalPacketConflict("The existing validation packet differs from its recorded execution.")
    return previous.id, previous_raw, None


def initialize_packet(db, row):
    inputs = _json(row.input_packet)
    if not inputs.get("canonical_launch"):
        return
    directory = validation.ticket_evidence_dir(row.ticket_id)
    path = directory / "validation.json"
    captured = read_canonical_launch(db, row.id)
    previous = read_previous_owned_packet(db, row, path)
    previous_raw = None
    recovery = None
    if previous is not None:
        previous_id, previous_raw, recovery = previous
    if previous is not None and recovery is None:
        prior_packet = json.loads(previous_raw)
        if (prior_packet.get("source") != captured["source"] or prior_packet.get("project_id") != row.project_id or
                prior_packet.get("launch", {}).get("session_id") != previous_id):
            raise validation.CanonicalPacketConflict("The existing validation packet belongs to a different request.")
    packet = {
        "schema_version": 2, "ticket_id": row.ticket_id, "project_id": row.project_id,
        "board_id": captured["board_id"], "base_commit": captured["baseline"]["head_commit"],
        "head_commit": captured["baseline"]["head_commit"], "branch": None,
        "source": captured["source"],
        "contract": {**captured["contract"], "request_literals": captured["literals"]},
        "launch": {"session_id": row.id}, "proof": {"backups": [], "captures": []},
        "landed": {"environment_reads": {}}, "worker": {}, "checker": {},
        "runtime_observations": [], "report": {}, "run_status": row.status,
    }
    _literal_check(directory, packet)
    if previous_raw is not None:
        packet["previous_packet"] = _artifact(directory, "previous", previous_raw)
    if recovery:
        packet["previous_packet_recovery"] = recovery
    raw = json.dumps(packet, ensure_ascii=False).encode()
    if previous_raw is None:
        from .evidence_files import replace_evidence_bytes

        if path.exists():
            # A leftover packet from an earlier finished run must not block relaunch.
            replace_evidence_bytes(path, raw)
        else:
            try:
                with path.open("xb") as stream:
                    stream.write(raw)
            except FileExistsError:
                replace_evidence_bytes(path, raw)
    elif not _replace_owned(path, raw, hashlib.sha256(previous_raw).hexdigest()):
        raise validation.CanonicalPacketConflict("The existing validation packet changed during launch.")
    inputs["canonical_packet"] = {"file": path.name, "sha256": hashlib.sha256(raw).hexdigest(),
                                  "session_id": row.id}
    row.input_packet = json.dumps(inputs, ensure_ascii=False)
    refresh_packet(db, row)


def _replace_owned(path, raw, expected_digest):
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        stream.write(raw)
        temporary = Path(stream.name)
    try:
        if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != expected_digest:
            return False
        os.replace(temporary, path)
        return True
    finally:
        temporary.unlink(missing_ok=True)


def refresh_packet(db, row, *, finished=False):
    inputs = _json(row.input_packet)
    owner = inputs.get("canonical_packet")
    if not isinstance(owner, dict) or owner.get("session_id") != row.id or owner.get("file") != "validation.json":
        return False
    directory = validation.ticket_evidence_dir(row.ticket_id)
    path = directory / "validation.json"
    if path.is_symlink() or not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != owner["sha256"]:
        owner["update_blocked"] = "The canonical packet changed outside this execution; preserving its contents."
        row.input_packet = json.dumps(inputs, ensure_ascii=False)
        return False
    packet = json.loads(path.read_bytes())
    if packet.get("launch", {}).get("session_id") != row.id or packet.get("ticket_id") != row.ticket_id:
        return False
    captured = read_canonical_launch(db, row.id)
    ticket = db.get(KanbanTicket, row.ticket_id)
    now = utc_now_naive()
    chat_id, turn_id = inputs.get("chat_id"), inputs.get("turn_id")
    item = db.query(DevelopmentWorkItem).filter_by(chat_id=chat_id, local_ticket_id=row.ticket_id).first() if chat_id else None
    if item is not None:
        from distr.core.workflow.development_control import _thread_time_payload
        timer = _thread_time_payload(item, now)
        lane = db.get(KanbanLane, ticket.lane_id).name if ticket and ticket.lane_id else None
        observation = {"session_id": row.id, "thread_id": chat_id, "lane": lane,
                       "timer_seconds": timer["seconds"], "running": timer["running"],
                       "observed_at_utc": _stamp(now)}
        if not packet["runtime_observations"] or observation != packet["runtime_observations"][-1]:
            packet["runtime_observations"].append(observation)
    sessions = []
    for execution in db.query(ProjectExecutionSession).filter_by(ticket_id=row.ticket_id).order_by(ProjectExecutionSession.id):
        scope = _json(execution.input_packet)
        sessions.append({"id": execution.id, "ticket_id": execution.ticket_id, "project_id": execution.project_id,
                         "board_id": captured["board_id"], "chat_id": scope.get("chat_id"), "turn_id": scope.get("turn_id"),
                         "run_id": execution.run_id,
                         "started_at": _stamp(execution.started_at), "completed_at": _stamp(execution.completed_at)})
    history = [{"id": change.id, "from_lane": change.from_lane, "to_lane": change.to_lane,
                "created_at": _stamp(change.created_at)} for change in db.query(KanbanTicketLaneHistory).filter_by(
                    ticket_id=row.ticket_id).order_by(KanbanTicketLaneHistory.id)]
    entries = [{"id": entry.id, "chat_id": entry.chat_id, "seconds": entry.seconds,
                "started_at": _stamp(entry.started_at), "ended_at": _stamp(entry.ended_at)}
               for entry in db.query(DevelopmentTimeEntry).filter_by(chat_id=chat_id).order_by(DevelopmentTimeEntry.id)] if chat_id else []
    live = [sample for sample in packet["runtime_observations"] if sample["running"] and sample["lane"] == "In Progress"]
    runtime = {"ticket_id": row.ticket_id, "sessions": sessions, "lane_changes": history, "timer_entries": entries}
    board_run_id = captured.get("board_dispatch_run_id")
    if board_run_id and not (type(turn_id) is int and turn_id > 0):
        dispatches = [entry for entry in sessions if entry["run_id"] == board_run_id]
    else:
        dispatches = [entry for entry in sessions if entry["chat_id"] == chat_id and entry["turn_id"] == turn_id]
    packet["launch"].update({"lane_history": _artifact(directory, "lanes", {"changes": history}),
                              "single_dispatch": len(dispatches) == 1})
    if len(live) >= 2 and live[-1]["timer_seconds"] > live[0]["timer_seconds"]:
        runtime["observed_start"] = {"session_id": row.id, "thread_id": chat_id, "lane": "In Progress",
                                     "timer_seconds": [live[0]["timer_seconds"], live[-1]["timer_seconds"]]}
        packet["launch"]["timer_delta_seconds"] = live[-1]["timer_seconds"] - live[0]["timer_seconds"]
    packet["launch"]["runtime"] = _artifact(directory, "runtime", runtime)
    packet["run_status"] = row.status
    packet["worker"] = {"session_id": str(row.id), "execution_session_id": row.id,
                        "provider": validation._execution_vendor(row) or row.route_backend, "model": row.selected_model}
    blockers = []
    if "observed_start" not in runtime:
        blockers.append("P0: two real In Progress timer observations with a positive delta are missing.")
    if not row.completed_at:
        blockers.append("The execution has not stopped.")
    if finished:
        try:
            root = captured["execution_root"]
            head = subprocess.run(["git", "--no-optional-locks", "-C", root, "rev-parse", "HEAD"],
                                  check=True, capture_output=True, timeout=30).stdout.decode().strip()
            branch = subprocess.run(["git", "--no-optional-locks", "-C", root, "rev-parse", "--abbrev-ref", "HEAD"],
                                    check=True, capture_output=True, timeout=30).stdout.decode().strip()
            diff = subprocess.run(["git", "--no-optional-locks", "-C", root, "diff", "--binary", "--no-ext-diff",
                                   packet["base_commit"], head, "--"], check=True, capture_output=True, timeout=30).stdout
            working_diff = subprocess.run(["git", "--no-optional-locks", "-C", root, "diff", "HEAD", "--binary",
                                           "--no-ext-diff"], check=True, capture_output=True, timeout=30).stdout
            status = subprocess.run(["git", "--no-optional-locks", "-C", root, "status", "--porcelain=v1", "-z",
                                     "--untracked-files=all"], check=True, capture_output=True, timeout=30).stdout
            packet["head_commit"] = head
            packet["branch"] = branch
            packet["proof"].update({"diff": _artifact(directory, "diff", redact_stop_report(diff.decode()).encode()),
                                      "diff_kind": "committed_candidate",
                                      "working_diff": _artifact(directory, "working-diff", redact_stop_report(working_diff.decode()).encode()),
                                      "status_before": captured["baseline"]["status"],
                                      "status_after": _artifact(directory, "status", redact_stop_report(status.decode()).encode())})
            if head == packet["base_commit"] and not packet["contract"]["read_only"]:
                try:
                    candidate = working_candidate(Path(root), captured["baseline"], captured["contract"].get("allowed_paths"))
                    if candidate:
                        candidate.update({"session_id": row.id, "working_diff": packet["proof"]["working_diff"],
                                          "status_after": packet["proof"]["status_after"]})
                        packet["proof"]["working_candidate"] = _artifact(directory, "working-candidate", candidate)
                except ValueError as error:
                    blockers.append(f"Local candidate evidence unavailable: {error}")
                blockers.append("G2 candidate replay is BLOCKED until authorized owner landing supplies a distinct candidate commit; working-tree differences are retained separately.")
        except (OSError, subprocess.SubprocessError, KeyError):
            blockers.append("The candidate HEAD, diff or final repository status could not be captured.")
    criterion_results = _ingest_results(db, directory, packet, row, blockers)
    if finished and packet["proof"].get("diff"):
        try:
            validation._check_actual_change(directory, packet)
            packet["proof"].update(scope_matches=True, unrelated_edits_preserved=True)
        except (ValueError, OSError, KeyError, TypeError, subprocess.SubprocessError):
            blockers.append("G2 actual scope and preservation verification did not pass.")
    required = [("G1 literal check", packet["contract"].get("literal_check")),
                ("G2 revert-test proof", packet["proof"].get("revert_check")),
                ("G5 independent judgement", packet["checker"].get("execution_session_id"))]
    if packet["contract"]["defect"] and not packet["contract"]["read_only"]:
        required.append(("G2 before/after reproduction", packet["proof"].get("after_reproduction")))
    if packet["contract"]["visual"] and not packet["contract"]["read_only"]:
        required.append(("G2 visual capture", packet["proof"].get("captures")))
    if not packet["contract"]["read_only"]:
        required.append(("G3 ancestry", packet["landed"].get("ancestry")))
        required.extend((f"G3 {environment} deployment", packet["landed"]["environment_reads"].get(environment))
                        for environment in packet["contract"].get("land_on", []))
    for name, value in required:
        if not value:
            blockers.append(name + " evidence is missing.")
    packet["blockers"] = blockers
    items = []
    for criterion in packet["contract"].get("criteria", {}):
        result = criterion_results.get(criterion)
        done = row.status == "completed" and result and result["receipt"].get("result") == "pass"
        items.append({"id": criterion, "state": "done" if done else "not-done", "live": False,
                      "environment": (packet["contract"].get("environments") or ["unspecified"])[0],
                      "reason": "Captured criterion check passed." if done else "Independent evidence is still required."})
        if not done:
            blockers.append(f"Criterion {criterion} has no matching successful execution receipt.")
    resolved = bool(items) and all(item["state"] == "done" for item in items)
    claims = {"status": "complete" if row.status == "completed" and resolved and not any(
              not reason.startswith("G5 independent") for reason in blockers) else "INCOMPLETE", "items": items,
              "criteria": {key: value["reference"] for key, value in criterion_results.items()},
              "for_owner": "Verification remains incomplete; no acceptance or live deployment is claimed."}
    if claims["status"] == "complete":
        claims["for_owner"] = "Independent judgement and owner acceptance remain pending; no live deployment is claimed."
    packet["blockers"] = blockers
    run = {"run_status": row.status, "completed_at": _stamp(row.completed_at), "error": row.error or ""}
    packet["report"].update({"artifact": _artifact(directory, "report", validation.render_report(claims).encode()),
                               "inputs": {"claims": _artifact(directory, "claims", claims), "run": _artifact(directory, "run", run)}})
    if packet["landed"].get("ancestry"):
        packet["report"]["inputs"]["ancestry"] = packet["landed"]["ancestry"]
    if len(packet["contract"].get("land_on", [])) == 1:
        environment = packet["contract"]["land_on"][0]
        if packet["landed"]["environment_reads"].get(environment):
            packet["report"]["inputs"]["deploy"] = packet["landed"]["environment_reads"][environment]
    from scripts.enforce_5_claims import check as check_claims

    files = packet["report"]["inputs"]
    try:
        code, fields = check_claims(SimpleNamespace(
            **{name: validation._artifact(directory, files[name]) if files.get(name) else "-"
               for name in ("ancestry", "deploy", "run")},
            report=validation._artifact(directory, files["claims"]), read_only=packet["contract"]["read_only"]))
    except (OSError, ValueError, KeyError, TypeError):
        code, fields = 2, {"run_status": row.status, "contradictions": []}
    packet["report"]["claims_check"] = _artifact(directory, "claims-check", {
        "check": "claims", "result": ("pass", "fail", "incomplete")[code],
        "timestamp_utc": _stamp(now), **fields})
    raw = json.dumps(packet, ensure_ascii=False).encode()
    if not _replace_owned(path, raw, owner["sha256"]):
        return False
    owner["sha256"] = hashlib.sha256(raw).hexdigest()
    row.input_packet = json.dumps(inputs, ensure_ascii=False)
    return True


def finish_packet(session_id, session_provider):
    with session_provider() as db:
        row = db.get(ProjectExecutionSession, session_id, with_for_update=True)
        if row is not None:
            refresh_packet(db, row, finished=True)
            db.commit()
