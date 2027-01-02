"""Independent close-out evidence for local Development tickets."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from fnmatch import fnmatchcase
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from distr.core.work_kernel.policy import (
    COMPLETE_LANE_NAMES as _COMPLETE_NAMES,
    INCOMING_CHANNEL_PROVIDERS as _INCOMING_CHANNEL_PROVIDERS,
    QA_LANE_NAMES as _QA_NAMES,
    ticket_field as _ticket_attr,
)

CORE_GATES = ("G1", "G2", "G3", "G4")
_COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


class ValidationBlocked(ValueError):
    """The requested transition has no independent evidence or acceptance."""


class CanonicalPacketConflict(ValidationBlocked):
    """A verified worker cannot start while an existing packet is protected."""


class EvidenceMissing(ValueError):
    def __init__(self, message, *, file=None, outcome=None):
        super().__init__(message)
        self.retrieval = {"operation": "read_local_artifact", "file": file,
                          "attempted": file is not None, "outcome": outcome or "reference_missing"}


class LocalCandidateNeedsReplay(EvidenceMissing):
    """An authenticated uncommitted candidate is available for scoped replay."""


def render_report(claims):
    """Generate the human report from the exact claim input the checker verifies."""
    from distr.core.secret_redaction import redact_stop_report

    lines = [claims["status"]]
    for item in claims["items"]:
        line = f"Criterion {item['id']}: {item['state']}; "
        line += f"live in {item['environment']}" if item["live"] else "not live"
        if item.get("reason"):
            line += f"; {item['reason']}"
        lines.append(line)
    lines.append("For the owner: " + (claims.get("for_owner") or "Nothing pending."))
    text = redact_stop_report("\n".join(lines) + "\n")
    return re.sub(r"(?<![\w:])/(?:[^\s/]+/)+[^\s,;]*", "[local path]", text)


def _read_json(path):
    payload = json.loads(path.read_bytes())
    if not isinstance(payload, dict):
        raise ValueError
    return payload


def ticket_evidence_dir(ticket_id):
    root = Path(os.environ.get("DECISIONS_EVIDENCE_DIR") or Path.home() / ".decisions" / "evidence")
    return root / str(int(ticket_id))


def _stamp(value):
    try:
        return datetime.fromisoformat(value).utcoffset() is not None
    except (TypeError, ValueError):
        return False


def _missing_result(result, gate, error):
    if error.retrieval.get("field"):
        remedy = (f"Capture {error.retrieval['field']} evidence for {gate} in this packet; "
                  "do not ask the owner for mechanical data.")
    else:
        remedy = (f"Restore the unchanged {error.retrieval['file']} artifact in this ticket's evidence packet."
                  if error.retrieval["file"] else "Capture the missing artifact reference in this ticket's evidence packet.")
    return {**result, "stopped_at": gate, "reason": str(error),
            "retrieval_attempts": [error.retrieval], "needs_owner_decision": False,
            "remedy": remedy}


def _field_missing(result, gate, error):
    known = set(("source quote transcript turn_record payload content type role input turn_id chat_id params "
                 "launch runtime lane_history session_id sessions ticket_id board_id project_id observed_start "
                 "timer_seconds timer_entries lane_changes started_at completed_at created_at ended_at seconds "
                 "thread_id to_lane contract criteria scope constraints defect visual high_risk read_only environments "
                 "land_on literal_check proof diff status_before status_after backups before_reproduction "
                 "after_reproduction output command commit environment environment_kind captured_at_utc revert_check "
                 "captures width height image comparison checker worker citations runs verdict provider fresh_session "
                 "worker_transcript_read clean_worktree landed ancestry environment_reads main_head deployed_commit "
                 "read_at_utc report inputs claims deploy run items id state live timestamp_utc run_status "
                 "baseline head_commit file_hashes allowed_paths request_literals independent_mechanical receipt").split())
    key = error.args[0] if error.args else None
    field = key if isinstance(key, str) and key in known else "[unrecognized field]"
    missing = EvidenceMissing(f"The canonical {field} field is missing for {gate}.")
    missing.retrieval = {"operation": "read_canonical_field", "field": field,
                         "attempted": True, "outcome": "field_missing"}
    return _missing_result(result, gate, missing)


def _words(value):
    return isinstance(value, str) and bool(value.strip())


def _commit(value):
    return isinstance(value, str) and bool(_COMMIT.fullmatch(value))


def _acceptance_path(directory, verdict):
    return directory / f"validation-acceptance-{verdict['packet_sha256']}.json"


def _artifact(directory, reference):
    """Keep evidence lookups inside this ticket and check the captured digest."""
    if not isinstance(reference, dict) or not _words(reference.get("file")):
        raise EvidenceMissing("An artifact reference is missing.")
    try:
        path = directory / reference["file"]
        file = path.resolve(strict=True)
        if file != path.absolute() or not file.is_relative_to(directory.resolve(strict=True)) or not file.is_file():
            raise ValueError
        with file.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != reference.get("sha256"):
            raise ValueError
        return file
    except (OSError, RuntimeError, ValueError) as exc:
        name = Path(reference["file"]).name
        raise EvidenceMissing(f"Recorded artifact {name} is unreachable or has changed.", file=name,
                              outcome="unavailable_or_changed") from exc


def _receipt(directory, evidence, check, *, require_pass=True):
    file = _artifact(directory, evidence)
    try:
        receipt = _read_json(file)
    except (OSError, ValueError) as exc:
        raise EvidenceMissing("The checker receipt cannot be read.") from exc
    if receipt.get("check") != check or not _stamp(receipt.get("timestamp_utc")):
        raise EvidenceMissing("The checker receipt has no matching identity and timestamp.")
    if receipt.get("result") in {"blocked", "incomplete"}:
        raise EvidenceMissing("The checker could not complete the recorded check.")
    if require_pass and receipt.get("result") != "pass":
        raise ValueError("The independent check returned a failure.")
    return receipt


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _check_source_turn(directory, packet):
    source = packet["source"]
    verbatim = _artifact(directory, source.get("quote")).read_bytes()
    transcript = _artifact(directory, source.get("transcript")).read_bytes()
    turn = _read_json(_artifact(directory, source.get("turn_record")))
    if turn.get("type") == "response_item":
        payload = turn["payload"]
        metadata = payload["internal_chat_message_metadata_passthrough"]
        parts = payload["content"]
        _require(payload.get("type") == "message" and all(part.get("type") == "input_text" for part in parts),
                 "The source is not a text message.")
        role, turn_id = payload.get("role"), metadata.get("turn_id")
        text = "\n".join(part["text"] for part in parts)
    else:
        role, turn_id, text = turn.get("role"), turn.get("turn_id"), turn.get("input")
        if turn.get("type") == "ticket_request":
            _check_trusted_launch(directory, packet)
        else:
            _require(type(turn.get("chat_id")) is int and turn["chat_id"] > 0 and turn["chat_id"] == source.get("chat_id"),
                     "The native source turn does not belong to the named conversation.")
    _require(role == "user" and (type(turn_id) is int or _words(turn_id)) and str(turn_id) == str(source.get("turn_id"))
             and _words(text) and text.encode() == transcript and bool(verbatim) and verbatim in transcript,
             "The request quote and source turn could not be matched.")
    params = turn.get("params") or {}
    if isinstance(params, str):
        params = json.loads(params)
    telegram = params.get("telegram_source") if isinstance(params, dict) else None
    if telegram is not None:
        intake = _read_json(_artifact(directory, source.get("telegram_intake")))
        recorded = intake.get("metadata", {}).get("telegram_source")
        _require(isinstance(telegram, dict) and recorded == telegram and
                 _words(telegram.get("intake_uid")) and intake.get("intake_uid") == telegram["intake_uid"],
                 "The Telegram batch does not match its captured ingestion record.")
        messages = telegram.get("source_messages")
        _require(isinstance(messages, list) and bool(messages) and all(
            isinstance(message, dict) and _words(message.get("message_id")) and _words(message.get("text"))
            for message in messages) and
            [message["message_id"] for message in messages] == telegram.get("message_ids") and
            len({message["message_id"] for message in messages}) == len(messages) and
            any(verbatim in message["text"].encode() for message in messages),
            "The request quote must occur in one original Telegram message, with its exact message identity.")


def _launch_time(value):
    if not _stamp(value):
        raise EvidenceMissing("Launch evidence needs timezone-aware timestamps.")
    return datetime.fromisoformat(value)


def _check_launch(directory, packet):
    launch = packet["launch"]
    _artifact(directory, launch.get("lane_history"))
    receipt = _read_json(_artifact(directory, launch.get("runtime")))
    ticket_id = packet["ticket_id"]
    _require(receipt.get("ticket_id") == ticket_id, "Launch evidence belongs to another ticket.")
    sessions = receipt["sessions"]
    session_id = launch.get("session_id")
    _require(type(session_id) is int and session_id > 0, "P0 requires a linked session.")
    matching = [row for row in sessions if row["id"] == session_id]
    _require(len(matching) == 1, "The linked execution session could not be identified uniquely.")
    session = matching[0]
    _require(all(session.get(key) == packet.get(key) for key in ("ticket_id", "board_id", "project_id")),
             "The linked session belongs to another ticket, board or project.")
    turn_id, thread_id = session.get("turn_id"), session.get("chat_id")
    _require(type(thread_id) is int and thread_id > 0, "The linked session has no Development thread.")
    if type(turn_id) is int and turn_id > 0:
        dispatches = [row for row in sessions if row["chat_id"] == thread_id and row["turn_id"] == turn_id]
    else:
        run_id = session.get("run_id")
        _require(type(run_id) is int and run_id > 0, "The linked session has no user turn or human board dispatch.")
        captured = _check_trusted_launch(directory, packet)
        _require(captured.get("board_dispatch_run_id") == run_id,
                 "The linked session has no matching human board dispatch.")
        dispatches = [row for row in sessions if row.get("run_id") == run_id]
    _require(launch.get("single_dispatch") is True and len(dispatches) == 1,
             "The user request did not have exactly one execution session.")
    sample = receipt["observed_start"]
    seconds = sample["timer_seconds"]
    delta = launch.get("timer_delta_seconds")
    _require(sample["session_id"] == session_id and sample["thread_id"] == thread_id
             and sample["lane"] == "In Progress" and isinstance(seconds, list) and len(seconds) == 2
             and all(type(sec) is int and sec >= 0 for sec in seconds) and type(delta) is int
             and delta > 0 and seconds[1] - seconds[0] == delta,
             "The observed timer did not advance for the linked session in In Progress.")
    start = _launch_time(session["started_at"])
    end = _launch_time(session["completed_at"])
    transitions = [_launch_time(row["created_at"]) for row in receipt["lane_changes"]
                   if row["to_lane"] == "In Progress"]
    during = [stamp for stamp in transitions if start <= stamp < end]
    _require(len(during) == 1, "The move to In Progress did not occur once during the linked session.")
    _require(any(row["chat_id"] == thread_id and type(row["seconds"]) is int and row["seconds"] >= delta
                 and _launch_time(row["started_at"]) <= during[0] < _launch_time(row["ended_at"])
                 for row in receipt["timer_entries"]),
             "The thread timer was not running when the ticket moved to In Progress.")


def _check_trusted_launch(directory, packet):
    """The execution row, rather than the worker packet, owns the initial contract."""
    from distr.core.db import get_session
    from distr.core.db.kanban import ProjectExecutionSession
    from distr.core.kanban.canonical_launch import read_canonical_launch

    with get_session() as db:
        captured = read_canonical_launch(db, packet["launch"]["session_id"])
        board_run_id = captured.get("board_dispatch_run_id")
        if board_run_id:
            executions = db.query(ProjectExecutionSession.id).filter_by(run_id=board_run_id).all()
            _require(len(executions) == 1, "The human board dispatch has more than one execution session.")
    _require(isinstance(captured, dict) and all(captured.get(key) == packet.get(key)
             for key in ("ticket_id", "board_id", "project_id")),
             "The packet has no matching application-owned launch capture.")
    _require(captured.get("source") == packet.get("source"),
             "The original source differs from the application-owned launch capture.")
    if captured["source"].get("redacted"):
        raise EvidenceMissing("Original literal verification cannot use redacted source replacements.")
    contract, original = packet["contract"], captured["contract"]
    for key, value in original.items():
        if key in {"defect", "visual", "high_risk"}:
            _require(value is not True or contract.get(key) is True, "A captured applicability flag was lowered.")
        elif key == "read_only":
            _require(value is not False or contract.get(key) is False, "Implementation work cannot become read-only.")
        elif key != "literal_check":
            _require(contract.get(key) == value, "The contract differs from its application-owned launch capture.")
    literals = captured.get("literals")
    _require(isinstance(literals, list) and any(map(_words, literals)) and all(isinstance(line, str) for line in literals) and
             isinstance(contract.get("request_literals"), list) and
             all(line in contract["request_literals"] for line in literals),
             "The contract omits literal request lines from its trusted launch capture.")
    quote = _artifact(directory, captured["source"]["quote"]).read_bytes()
    _require(all(line.encode() in quote for line in literals), "Captured literal lines do not match the original quote.")
    _require(all(line in contract["constraints"] for line in literals
                 if re.search(r"\b(?:never|must|only|do not)\b", line, re.I)),
             "Non-negotiable constraints must be copied verbatim into the contract.")
    return captured


def _authenticated_checker(directory, packet):
    """Bind judgement to a real completed checker execution and its actual route."""
    from distr.core.db import get_session
    from distr.core.db.kanban import ProjectExecutionSession

    checker = packet["checker"]
    if packet["contract"]["high_risk"] or checker.get("kind") == "owner":
        _authenticated_mechanical(directory, packet)
        from distr.core.db import Chat
        from distr.core.db.kanban import KanbanTicket

        with get_session() as db:
            ticket = db.get(KanbanTicket, packet["ticket_id"])
            turn = db.get(Chat, checker.get("owner_turn_id")) if type(checker.get("owner_turn_id")) is int else None
            _require(ticket is not None and turn is not None and not turn.is_hidden and
                     turn.parent_id == ticket.source_chat_id and checker.get("kind") == "owner" and
                     turn.input == f"Verify ticket #{packet['ticket_id']} at {packet['head_commit']}",
                     "The owner's judgement needs the exact persisted review turn for this ticket and commit.")
        return
    execution_id = checker.get("execution_session_id")
    _require(type(execution_id) is int and execution_id > 0,
             "An actual independent checker execution session is required.")
    _authenticated_mechanical(directory, packet)
    with get_session() as db:
        row = db.get(ProjectExecutionSession, execution_id)
        worker = db.get(ProjectExecutionSession, packet["launch"]["session_id"])
        _require(row is not None and worker is not None and row.id != worker.id and
                 row.ticket_id == packet["ticket_id"] and row.project_id == packet["project_id"] and
                 row.route_type == "validation_judgment" and row.status == "completed" and row.completed_at is not None,
                 "The named checker is not a completed independent judgement execution for this ticket.")
        context, outcome = json.loads(row.input_packet or "{}"), json.loads(row.output_packet or "{}")
        _require(set(context) == {"canonical_packet", "head_commit"} and
                 context["head_commit"] == packet["head_commit"] and
                 _read_json(_artifact(directory, context["canonical_packet"])) == judgment_input(packet),
                 "The checker context was not restricted to this exact canonical packet.")
        _require(outcome.get("judgment") == "pass" and outcome.get("citations") == checker.get("citations") and
                 outcome.get("head_commit") == packet["head_commit"] and _words(row.selected_model),
                 "The checker result does not bind its verdict, citations, model and candidate commit.")
        checker_vendor, worker_vendor = _execution_vendor(row), _execution_vendor(worker)
        _require(checker_vendor is not None and worker_vendor is not None and
                 checker.get("provider") == checker_vendor and packet["worker"].get("provider") == worker_vendor,
                 "The declared providers differ from the actual execution routes.")
        _require(checker_vendor != worker_vendor,
                 "The checker and worker executions used the same provider.")


def _authenticated_mechanical(directory, packet):
    from distr.core.db import get_session
    from distr.core.db.kanban import ProjectExecutionSession
    from .closeout import input_digest

    reference = packet.get("independent_mechanical") or {}
    identity = reference.get("execution_session_id")
    _require(type(identity) is int and identity > 0,
             "A real independent mechanical close-out execution is required.")
    receipt = _read_json(_artifact(directory, reference.get("receipt")))
    with get_session() as db:
        row = db.get(ProjectExecutionSession, identity)
        _require(row is not None and row.ticket_id == packet["ticket_id"] and row.project_id == packet["project_id"] and
                 row.route_type == "validation_mechanical" and row.status == "completed" and row.completed_at is not None and
                 json.loads(row.output_packet or "{}") == receipt and receipt.get("input_sha256") == input_digest(packet),
                 "The mechanical receipt does not match its actual execution and canonical input.")
    _require(receipt.get("gates", {}).get("G1") == receipt.get("gates", {}).get("G4") == "pass" and
             all(receipt.get("gates", {}).get(gate) in {"pass", "skipped"} for gate in ("G2", "G3")),
             "The actual independent mechanical checks did not pass.")
    suite = receipt.get("process_receipts", {}).get("G2", {})
    try:
        output = json.loads(suite.get("output", ""))
    except (TypeError, ValueError) as exc:
        raise EvidenceMissing("The actual revert process did not retain its clean-worktree evidence.") from exc
    _require(suite.get("exit_code") == 0 and output.get("result") == "pass" and
             output.get("clean_candidate_before") is True and output.get("base_commit") == packet["base_commit"] and
             output.get("fix_commit") == packet["head_commit"],
             "The actual checker did not prove a clean candidate worktree at the recorded commits.")
    if packet["contract"]["defect"] and not packet["contract"]["read_only"]:
        reproductions = receipt.get("reproductions", {})
        before, after = reproductions.get("before", {}), reproductions.get("after", {})
        commands = {row["command"] for row in packet["contract"]["criteria"].values()}
        _require(before.get("commit") == packet["base_commit"] and after.get("commit") == packet["head_commit"] and
                 before.get("exit_code") == 1 and after.get("exit_code") == 0 and
                 before.get("command") == after.get("command") and before.get("command") in commands and
                 before.get("environment") == after.get("environment") and
                 before.get("environment") in packet["contract"]["environments"] and
                 before.get("environment_kind") == after.get("environment_kind") and
                 before.get("environment_kind") in {"dev", "staging"},
                 "The actual reproduction processes do not prove the same approved base/fix check and environment.")
        for run in (before, after):
            _require(run.get("confinement") == "os_scratch_only" and run.get("environment_source") == "captured_contract" and
                     isinstance(run.get("configuration_sha256"), dict) and all(
                         isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)
                         for digest in run["configuration_sha256"].values()) and
                     _stamp(run.get("started_at_utc")) and _stamp(run.get("completed_at_utc")),
                     "The actual reproduction lacks confinement, observed configuration or process timestamps.")
        times = [datetime.fromisoformat(run[key]) for run in (before, after)
                 for key in ("started_at_utc", "completed_at_utc")]
        _require(times == sorted(times), "The actual base/fix reproduction process order is invalid.")
    claims = _read_json(_claims_inputs(directory, packet)["claims"])
    for item in claims["items"]:
        if item["state"] != "done":
            continue
        identity = str(item["id"])
        run = receipt.get("criteria", {}).get(identity, {})
        _require(run.get("check") == "criterion" and str(run.get("criterion_id")) == identity and
                 run.get("head_commit") == packet["head_commit"] and
                 run.get("command") == packet["contract"]["criteria"][identity]["command"] and
                 run.get("exit_code") == 0 and run.get("result") == "pass" and
                 run.get("confinement") == "os_scratch_only" and
                 run.get("environment") in packet["contract"]["environments"] and
                 isinstance(run.get("configuration_sha256"), dict) and
                 _stamp(run.get("started_at_utc")) and _stamp(run.get("completed_at_utc")) and
                 datetime.fromisoformat(run["started_at_utc"]) <= datetime.fromisoformat(run["completed_at_utc"]),
                 "A done criterion lacks its actual independent confined command execution at the candidate commit.")


def judgment_input(packet):
    """Freeze reviewable evidence without circular references to the verdict it produces."""
    checker = packet.get("checker") or {}
    return {**{key: value for key, value in packet.items() if key != "checker"},
            "mechanical_checker": {"session_id": checker.get("session_id"), "runs": checker.get("runs")}}


def _execution_vendor(row):
    transport = str(row.route_backend or "").casefold()
    if transport in {"codex", "openai"}:
        return "openai"
    if transport in {"claude_code", "anthropic"}:
        return "anthropic"
    for vendor, pattern in (("openai", r"(?:^|/)(?:gpt-|o[134](?:-|$))"),
                            ("anthropic", r"(?:^|/)claude-"), ("google", r"(?:^|/)gemini-"),
                            ("deepseek", r"(?:^|/)deepseek")):
        if re.search(pattern, str(row.selected_model or "").casefold()):
            return vendor
    return transport if transport in {"google", "deepseek"} else None


def _authenticate_acceptance(packet, acceptance):
    from distr.core.db import Chat, get_session
    from distr.core.db.kanban import KanbanTicket

    with get_session() as db:
        ticket = db.get(KanbanTicket, packet["ticket_id"])
        turn = db.get(Chat, acceptance["turn_id"])
        expected = f"Accept ticket #{packet['ticket_id']}" + (
            f" with {acceptance['gate']} failed" if acceptance.get("gate") else "")
        _require(ticket is not None and turn is not None and not turn.is_hidden and ticket.source_chat_id and
                 turn.parent_id == ticket.source_chat_id and turn.input == acceptance["words"] == expected,
                 "The acceptance file does not match the actual visible same-ticket owner turn.")
        params = json.loads(turn.params or "{}")
        _require(isinstance(params, dict) and not any(params.get(key) for key in
                 ("generated", "is_generated", "synthetic_input", "automation_id")) and
                 params.get("role") != "assistant", "Generated input cannot accept a ticket.")
        _require(isinstance(turn.created_date, datetime), "The actual owner turn has no creation timestamp.")
        created = turn.created_date.replace(tzinfo=timezone.utc) if turn.created_date.tzinfo is None else turn.created_date
        _require(datetime.fromisoformat(acceptance["accepted_at_utc"]) >= created,
                 "The acceptance record predates the actual owner source turn.")


def _g1(directory, packet):
    contract = packet["contract"]
    source = packet["source"]
    _require(all(_words(contract.get(key)) for key in ("scope", "constraints")),
             "The scope and constraints are required.")
    criteria = contract.get("criteria")
    _require(isinstance(criteria, dict) and bool(criteria) and all(
        _words(key) and isinstance(row, dict) and _words(row.get("observable")) and _words(row.get("command"))
        for key, row in criteria.items()
    ), "Every criterion needs an observable result and an exact check.")
    _require(all(re.sub(r"\W+", " ", row["observable"]).strip().casefold()
                 not in {"works as expected", "it works as expected"} for row in criteria.values()),
             "Every criterion needs a concrete observable result; works as expected is not evidence.")
    _require(all(type(contract.get(flag)) is bool for flag in ("defect", "visual", "high_risk", "read_only")),
             "Contract risk and applicability flags are required.")
    envs, live = contract.get("environments"), contract.get("land_on")
    _require(isinstance(envs, list) and bool(envs) and all(map(_words, envs)) and
             isinstance(live, list) and all(map(_words, live)) and set(live).issubset(envs) and
             (not contract["read_only"] or not live), "The contract must name its environments and live targets.")
    literals = _receipt(directory, contract.get("literal_check"), "literals")
    _require(literals.get("quote_sha256") == source["quote"]["sha256"] and
             literals.get("transcript_sha256") == source["transcript"]["sha256"] and
             literals.get("quote_in_transcript") is True, "The literal check belongs to different request evidence.")


def record_checker_run(directory, command, result, checker_identity):
    """Record an executed checker process, returning a digest-bound artifact reference."""
    from distr.core.secret_redaction import redact_stop_report

    _require(_words(checker_identity) and type(result.returncode) is int, "Checker execution identity and exit code are required.")
    output = getattr(result, "stdout", "")
    if isinstance(output, bytes):
        output = output.decode("utf-8", errors="replace")
    _require(isinstance(output, str) and len(output.encode()) <= 4 * 1024 * 1024,
             "Checker stdout must be bounded text.")
    receipt = {
        "check": "checker_run", "command": redact_stop_report(command), "exit_code": result.returncode,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(), "checker_identity": checker_identity,
        "result": "pass" if result.returncode == 0 else "blocked" if result.returncode == 2 else "fail",
        "output": redact_stop_report(output),
    }
    raw = json.dumps(receipt).encode()
    digest = hashlib.sha256(raw).hexdigest()
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    name = f"checker-run-{digest}.json"
    (directory / name).write_bytes(raw)
    return {"file": name, "sha256": digest}


def _checker_run(directory, reference, checker, *, artifact=None):
    receipt = _receipt(directory, reference, "checker_run")
    _require(_words(receipt.get("command")) and type(receipt.get("exit_code")) is int
             and receipt["exit_code"] == 0 and _words(receipt.get("checker_identity"))
             and receipt["checker_identity"] == checker.get("session_id"),
             "A checker run needs its command, successful exit code, timestamp and checker identity.")
    if artifact is not None:
        _require(receipt.get("artifact_sha256") == artifact.get("sha256"),
                 "The checker run belongs to a different artifact.")
    return receipt


def _check_working_candidate(directory, packet):
    """Verify stop-time working evidence against the checkout without granting QA credit."""
    from distr.core.db import get_session
    from distr.core.db.kanban import ProjectExecutionSession
    from distr.core.kanban.canonical_launch import _git, read_canonical_launch, working_candidate
    from distr.core.secret_redaction import redact_stop_report

    def replay_identity(document):
        # Independent replay assigns a checker session and receipts in its scratch copy.
        checker = document.get("checker", {})
        return {**document, "checker": {
            key: value for key, value in checker.items() if key not in {"session_id", "runs"}
        }}

    session_id = packet["launch"]["session_id"]
    with get_session() as db:
        row = db.get(ProjectExecutionSession, session_id)
        owner = json.loads(row.input_packet or "{}").get("canonical_packet") if row else None
        _require(isinstance(owner, dict) and owner.get("session_id") == session_id
                 and owner.get("file") == "validation.json" and row.completed_at,
                 "Local candidate evidence needs its application-owned finished execution.")
        recorded = _artifact(directory, owner).read_bytes()
        _require(replay_identity(json.loads(recorded)) == replay_identity(packet),
                 "Local candidate evidence belongs to a different packet.")
        launch = read_canonical_launch(db, session_id)
    _require(all(launch[key] == packet.get(key) for key in ("ticket_id", "board_id", "project_id")),
             "The local candidate does not match the captured ticket, board and project.")
    proof = packet["proof"]
    candidate = _read_json(_artifact(directory, proof["working_candidate"]))
    _require(candidate.get("session_id") == session_id and all(candidate.get(key) == proof.get(key)
             for key in ("working_diff", "status_after")),
             "The local candidate has different diff or status references.")
    try:
        root = Path(launch["execution_root"]).resolve(strict=True)
        observed = working_candidate(root, launch["baseline"], launch["contract"].get("allowed_paths"))
        current = {
            "working_diff": _git(root, "diff", "HEAD", "--binary", "--no-ext-diff"),
            "status_after": _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all"),
        }
    except (OSError, subprocess.SubprocessError) as exc:
        raise EvidenceMissing("The local candidate repository is unavailable for re-verification.") from exc
    _require(observed and all(candidate.get(key) == value for key, value in observed.items()),
             "The uncommitted candidate path, contents or mode changed after worker stop.")
    for key, value in current.items():
        _require(_artifact(directory, proof[key]).read_bytes() == redact_stop_report(value.decode()).encode(),
                 "The uncommitted candidate diff or repository status changed after worker stop.")
    return root, candidate["files"]


def _g2(directory, packet):
    contract = packet["contract"]
    proof = packet["proof"]
    if packet.get("base_commit") == packet.get("head_commit") and proof.get("working_candidate"):
        _check_working_candidate(directory, packet)
        raise LocalCandidateNeedsReplay("The uncommitted candidate matches its recorded evidence. Independent replay is still required.")
    _require(all(_commit(packet.get(key)) for key in ("base_commit", "head_commit")) and
             packet["base_commit"] != packet["head_commit"] and _words(packet.get("branch")),
             "An exact base, distinct head and branch are required.")
    _check_actual_change(directory, packet)
    for key in ("diff", "status_before", "status_after"):
        _artifact(directory, proof.get(key))
    _require(proof.get("unrelated_edits_preserved") is True and proof.get("scope_matches") is True,
             "The checker found scope drift or unrelated edits.")
    if not isinstance(proof.get("backups"), list):
        raise EvidenceMissing("The checker did not list required backups.")
    for backup in proof["backups"]:
        _artifact(directory, backup)
    if contract["defect"] and not contract["read_only"]:
        baseline, fixed = proof["before_reproduction"], proof["after_reproduction"]
        for record in (baseline, fixed):
            _authenticate_reproduction(directory, packet, record)
            _artifact(directory, record.get("output"))
            _require(_stamp(record.get("captured_at_utc")) and _words(record.get("command")),
                     "A reproduction command and capture time are required.")
        _require(baseline["commit"] == packet["base_commit"] and fixed["commit"] == packet["head_commit"] and
                 baseline["environment"] == fixed["environment"] and
                 baseline["environment"] in contract["environments"] and baseline["environment_kind"] in {"dev", "staging"} and
                 fixed["environment_kind"] == baseline["environment_kind"] and baseline["command"] == fixed["command"] and
                 baseline["result"] == "fail" and fixed["result"] == "pass",
                 "The same reproduction must fail on the base and pass on the fix in dev or staging.")
        _require(datetime.fromisoformat(baseline["captured_at_utc"]) <=
                 datetime.fromisoformat(fixed["captured_at_utc"]),
                 "The before-fix reproduction was captured after the after-fix reproduction.")
    tests = _receipt(directory, proof.get("revert_check"), "revert_test", require_pass=False)
    _require(tests.get("base_commit") == packet["base_commit"] and tests.get("fix_commit") == packet["head_commit"],
             "The revert check belongs to different commits.")
    relevant = tests.get("relevant_test_files")
    _require(isinstance(relevant, list) and bool(relevant) and all(map(_words, relevant))
             and type(tests.get("suite_total")) is int and tests["suite_total"] > 0,
             "The revert check does not identify the relevant test suite.")
    names = tests.get("suite_test_names")
    _require(isinstance(names, list) and all(map(_words, names)) and len(set(names)) == len(names)
             and len(names) == tests["suite_total"], "The revert check must record actual test names and counts.")
    _require(tests.get("suite_passed") is True, "The relevant test suite failed on the candidate commit.")
    witnesses = tests.get("named_failed_when_reverted")
    _require(isinstance(witnesses, list) and bool(witnesses) and all(map(_words, witnesses))
             and set(witnesses).issubset(names),
             "No named test was shown to pass on the candidate and fail on revert.")
    _require(tests.get("result") == "pass", "The revert check result conflicts with its evidence.")
    if contract["visual"] and not contract["read_only"]:
        verified_at = [datetime.fromisoformat(tests["timestamp_utc"])]
        if contract["defect"]:
            verified_at.append(datetime.fromisoformat(proof["after_reproduction"]["captured_at_utc"]))
        captures = proof.get("captures")
        if not captures:
            raise EvidenceMissing("The visual capture is missing.")
        for capture in captures:
            _authenticate_capture(directory, packet, capture)
            _artifact(directory, capture.get("image"))
            _require(capture.get("commit") == packet["head_commit"] and _stamp(capture.get("captured_at_utc")) and
                     all(type(capture.get(key)) is int and capture[key] > 0 for key in ("width", "height")) and
                     _words(capture.get("comparison")),
                     "Each capture must be reviewed and identify its exact build and resolution.")
            _require(all(datetime.fromisoformat(capture["captured_at_utc"]) >= stamp for stamp in verified_at),
                     "A visual capture predates the successful reproduction or verification receipt.")
            if not capture.get("capture_event_id"):
                _checker_run(directory, capture.get("checker_run"), packet["checker"], artifact=capture["image"])
            if "fidelity_threshold" in contract or "score" in capture:
                _require(_words(capture.get("scorer")) and
                         type(capture.get("score")) in (int, float) and
                         type(contract.get("fidelity_threshold")) in (int, float) and
                         capture["score"] > contract["fidelity_threshold"], "The fidelity threshold was not met.")


def _verification_event(packet, identity):
    from distr.core.db import get_session
    from distr.core.db.kanban import ProjectExecutionEvent, ProjectExecutionSession

    _require(type(identity) is int and identity > 0, "An actual verification-process event is required.")
    with get_session() as db:
        event = db.get(ProjectExecutionEvent, identity)
        session = db.get(ProjectExecutionSession, packet["launch"]["session_id"])
        _require(event is not None and session is not None and event.session_id == session.id and
                 session.ticket_id == packet["ticket_id"] and session.project_id == packet["project_id"] and
                 event.event_type == "verification_process_completed",
                 "The verification-process event does not belong to this actual execution.")
        payload = json.loads(event.payload or "{}")
    _require((payload.get("verification_snapshot") or {}).get("kind") != "uncommitted_working_snapshot",
             "An uncommitted working snapshot cannot prove execution of the recorded commit.")
    _require(payload.get("clean_candidate_before") is True and payload.get("clean_candidate_after") is True,
             "Actual process provenance must show a clean candidate before and after verification.")
    _require(payload.get("source") == "project_tool" and payload.get("command") in {
        row["command"] for row in packet["contract"]["criteria"].values()} and
        payload.get("environment") in packet["contract"]["environments"] and
        _stamp(payload.get("started_at_utc")) and _stamp(payload.get("completed_at_utc")) and
        datetime.fromisoformat(payload["started_at_utc"]) <= datetime.fromisoformat(payload["completed_at_utc"]),
        "The actual process was not a captured criterion check in its named environment.")
    return payload


def _authenticate_reproduction(directory, packet, record):
    actual = _verification_event(packet, record.get("process_event_id"))
    _require(all(actual.get(key) == record.get(key) for key in ("command", "commit", "environment", "environment_kind")) and
             actual.get("exit_code") == (1 if record.get("result") == "fail" else 0) and
             _stamp(record.get("captured_at_utc")) and
             datetime.fromisoformat(record["captured_at_utc"]) >= datetime.fromisoformat(actual["completed_at_utc"]),
             "The reproduction record differs from its actual command, commit, environment or completion time.")
    output = _artifact(directory, record.get("output"))
    if actual.get("output"):
        _require(record.get("output") == actual["output"], "The reproduction uses different actual process output.")
    else:
        _require(hashlib.sha256(output.read_bytes()).hexdigest() == actual.get("stdout_sha256"),
                 "The reproduction output does not match the actual process stdout.")


def _authenticate_capture(directory, packet, capture):
    from distr.core.db import get_session
    from distr.core.db.kanban import ProjectExecutionEvent

    identity = capture.get("capture_event_id")
    _require(type(identity) is int and identity > 0, "An actual capture-process event is required.")
    with get_session() as db:
        event = db.get(ProjectExecutionEvent, identity)
        _require(event is not None and event.session_id == packet["launch"]["session_id"] and
                 event.event_type == "visual_capture_completed", "The capture is not from the linked actual execution.")
        actual = json.loads(event.payload or "{}")
    _require(actual.get("source") in {"browser_bridge", "screenshot_analyzer"} and
             all(actual.get(key) == capture.get(key) for key in ("image", "width", "height", "commit")) and
             actual.get("environment") == capture.get("environment") and
             actual.get("environment") in (packet["contract"]["land_on"] or packet["contract"]["environments"]) and
             _stamp(actual.get("captured_at_utc")) and _stamp(capture.get("captured_at_utc")) and
             datetime.fromisoformat(actual["captured_at_utc"]) == datetime.fromisoformat(capture["captured_at_utc"]),
             "The capture bytes, resolution, commit or time differ from the actual capture process.")
    _artifact(directory, actual["image"])
    process = _verification_event(packet, actual.get("process_event_id"))
    _require(process.get("exit_code") == 0 and process.get("commit") == actual["commit"] and
             process.get("environment") == actual["environment"] and
             datetime.fromisoformat(process["completed_at_utc"]) <= datetime.fromisoformat(actual["captured_at_utc"]),
             "The capture predates or does not match a successful actual criterion verification.")


def _check_actual_change(directory, packet):
    from distr.core.db import get_session
    from distr.core.db.projects import Project
    from distr.core.kanban.canonical_launch import read_canonical_launch
    from distr.core.project_cli_backends.model_policy import checker_diff_evidence
    from distr.core.secret_redaction import redact_stop_report

    with get_session() as db:
        captured = read_canonical_launch(db, packet["launch"]["session_id"])
        project = db.get(Project, packet["project_id"])
        if project is None or not project.folder_location:
            raise EvidenceMissing("The captured project repository is unavailable for scope verification.")
        source_root = Path(project.folder_location).resolve(strict=True)
        root = Path(captured.get("execution_root") or source_root).resolve(strict=True)
    baseline, proof, contract = captured["baseline"], packet["proof"], packet["contract"]
    _require(packet["base_commit"] == baseline["head_commit"],
             "The candidate base differs from the observed launch HEAD.")

    def git_at(repository, *args):
        try:
            return subprocess.run(["git", "--no-optional-locks", "-C", str(repository), *args],
                                  capture_output=True, check=True, timeout=30).stdout
        except (OSError, subprocess.SubprocessError) as exc:
            raise EvidenceMissing("The captured repository could not provide the required read-only git evidence.") from exc

    def git(*args):
        return git_at(root, *args)

    if root != source_root:
        common = lambda repository: (repository / git_at(repository, "rev-parse", "--git-common-dir").decode().strip()).resolve()
        _require(common(root) == common(source_root), "The execution worktree no longer belongs to the source repository.")
        original = captured.get("source_baseline")
        _require(isinstance(original, dict), "The isolated execution has no preserved source baseline.")
        _require(_artifact(directory, original["status"]).read_bytes() == redact_stop_report(
            git_at(source_root, "status", "--porcelain=v1", "-z", "--untracked-files=all").decode()).encode(),
            "The original source checkout changed during isolated execution.")
        _artifact(directory, original["diff"])
        for name, expected in original["file_hashes"].items():
            file = source_root / name
            _require(not file.is_symlink() and file.resolve().is_relative_to(source_root),
                     "An original dirty path no longer resolves inside the source repository.")
            current = hashlib.sha256(file.read_bytes()).hexdigest() if file.is_file() else None
            _require(current == expected, "Original dirty content changed during isolated execution.")

    try:
        scope = checker_diff_evidence(root, packet["base_commit"], packet["head_commit"])
    except (OSError, subprocess.SubprocessError) as exc:
        raise EvidenceMissing("The exact candidate diff is unavailable in the captured project repository.") from exc
    allowed = captured["contract"].get("allowed_paths")
    if not isinstance(allowed, list) or not allowed or not all(map(_words, allowed)):
        raise EvidenceMissing("The captured contract needs authorized repository paths for the scope check.")
    _require(all(any(fnmatchcase(path, rule) or path.startswith(rule.rstrip("/") + "/") for rule in allowed)
                 for path in scope["paths"]), "The actual commit diff changes files outside the captured scope.")
    actual_diff = git("diff", "--binary", "--no-ext-diff", packet["base_commit"], packet["head_commit"], "--")
    _require(_artifact(directory, proof.get("diff")).read_bytes() == redact_stop_report(actual_diff.decode()).encode(),
             "The recorded diff differs from the actual candidate diff.")
    _require(_artifact(directory, proof.get("status_before")).read_bytes() ==
             _artifact(directory, baseline["status"]).read_bytes(),
             "The before-status differs from the independently captured launch status.")
    _artifact(directory, baseline["diff"])
    status = git("status", "--porcelain=v1", "-z", "--untracked-files=all")
    _require(_artifact(directory, proof.get("status_after")).read_bytes() == redact_stop_report(status.decode()).encode(),
             "The after-status differs from the actual repository status.")
    for name, expected in baseline["file_hashes"].items():
        file = root / name
        _require(not file.is_symlink() and file.resolve().is_relative_to(root),
                 "A captured dirty path no longer resolves inside the source repository.")
        current = hashlib.sha256(file.read_bytes()).hexdigest() if file.is_file() else None
        _require(current == expected, "Pre-existing dirty or untracked content changed after launch.")
    changed = set((git("diff", "HEAD", "--name-only", "-z", "--no-ext-diff") +
                   git("ls-files", "--others", "--exclude-standard", "-z")).decode().split("\0")) - {""}
    _require(changed.issubset(set(baseline["file_hashes"]) | set(scope["paths"])),
             "The source repository gained changes outside the candidate diff and original dirty state.")
    production = any(re.search(r"\b(?:prod|production|live)\b", env, re.I) for env in contract["land_on"])
    _require(not (scope["high_risk_path"] or production) or contract["high_risk"],
             "The actual diff or production target requires the high-risk contract flag.")
    backups = proof.get("backups")
    if not isinstance(backups, list):
        raise EvidenceMissing("The checker did not list required backups.")
    for path in scope["paths"]:
        needs_backup = path in baseline["file_hashes"] or scope["high_risk_path"] or contract["high_risk"]
        if not needs_backup:
            continue
        expected = baseline["file_hashes"].get(path)
        if path not in baseline["file_hashes"]:
            result = subprocess.run(["git", "--no-optional-locks", "-C", str(root), "show",
                                     f"{packet['base_commit']}:{path}"], capture_output=True, timeout=30)
            if result.returncode:
                continue  # A file absent at launch has no original content to back up.
            expected = hashlib.sha256(result.stdout).hexdigest()
        if expected is None:
            continue
        matching = [reference for reference in backups if reference.get("path") == path]
        _require(len(matching) == 1 and hashlib.sha256(_artifact(directory, matching[0]).read_bytes()).hexdigest() == expected,
                 "A dirty, untracked or high-risk changed file lacks its matching original-content backup.")
    return scope


def _g3(directory, packet):
    contract = packet["contract"]
    if contract["read_only"]:
        return
    landed = packet["landed"]
    repo = _receipt(directory, landed.get("ancestry"), "ancestry", require_pass=False)
    _require(repo.get("fix_commit") == packet["head_commit"] and _commit(repo.get("main_head")),
             "The ancestry check does not identify the candidate and remote main commits.")
    _require(repo.get("is_ancestor") is True, "The candidate is outside origin/main ancestry.")
    _require(repo.get("result") == "pass", "The ancestry result conflicts with its evidence.")
    from .landing_actions import authenticate_actions
    authenticate_actions(directory, packet)
    for env in contract["land_on"]:
        read = _receipt(directory, landed.get("environment_reads", {}).get(env), "live_deploy")
        _require(read.get("env") == env and read.get("main_head") == repo["main_head"] and read.get("match") is True and
                 _stamp(read.get("read_at_utc")) and _commit(read.get("deployed_commit")) and
                 (read["deployed_commit"] == repo["main_head"] or
                  (read.get("descendant") is True and read.get("contains_fix") is True)),
                 "The named environment does not prove the same main and fix.")
        if contract["visual"]:
            _require(all(datetime.fromisoformat(capture["captured_at_utc"]) >=
                         datetime.fromisoformat(read["read_at_utc"]) for capture in packet["proof"]["captures"]),
                     "A visual capture predates the landed environment read.")
    if landed.get("drift_found") is True:
        note = _read_json(_artifact(directory, landed.get("reconciliation")))
        _require(note.get("head_commit") == packet["head_commit"] and
                 set(note.get("environments", [])) == set(contract["land_on"]),
                 "The reconciliation belongs to a different candidate or environment.")
        for key in ("production_snapshot", "repository_diff", "revert"):
            _artifact(directory, note.get(key))
        sequence = note.get("sequence")
        _require(isinstance(sequence, list) and bool(sequence) and all(
            isinstance(item, dict) and _words(item.get("action")) and _stamp(item.get("timestamp_utc"))
            for item in sequence), "Reconciliation needs the recorded production/repository action order.")
        times = [datetime.fromisoformat(item["timestamp_utc"]) for item in sequence]
        _require(times == sorted(times), "Reconciliation action timestamps are out of order.")
        for item in sequence:
            _artifact(directory, item.get("evidence"))


def _claims_inputs(directory, packet):
    inputs = packet["report"]["inputs"]
    files = {key: _artifact(directory, inputs[key]) for key in ("claims", "run")}
    ancestry = inputs.get("ancestry")
    if ancestry is None and not packet["contract"]["read_only"]:
        raise EvidenceMissing("The completion claim needs a recorded ancestry check.")
    files["ancestry"] = _artifact(directory, ancestry) if ancestry is not None else None
    receipt = inputs.get("deploy")
    if receipt is None and packet["contract"]["land_on"]:
        raise EvidenceMissing("The deployment claim needs a recorded environment read.")
    return {**files, "deploy": _artifact(directory, receipt) if receipt is not None else None}


def _g4(directory, packet):
    report = packet["report"]
    contract = packet["contract"]
    _require(packet.get("run_status") == "completed", "The run is incomplete.")
    report_file = _artifact(directory, report.get("artifact"))
    claims = _receipt(directory, report.get("claims_check"), "claims")
    inputs = report["inputs"]
    files = _claims_inputs(directory, packet)
    report_claims = _read_json(files["claims"])
    _require(claims.get("input_sha256") == {key: inputs[key]["sha256"] if file else None for key, file in files.items()} and
             (contract["read_only"] or inputs["ancestry"] == packet["landed"]["ancestry"]),
             "The claims check belongs to different evidence.")
    items = report_claims["items"]
    criteria = contract["criteria"]
    _require(report_claims.get("status") == "complete" and claims.get("run_status") == "completed" and
             claims.get("contradictions") == [] and len(items) == len(criteria) and
             {str(item["id"]) for item in items} == set(criteria) and
             all(item["state"] in {"done", "skipped"} for item in items),
             "The report must resolve every criterion and match the completed run outcome.")
    for item in items:
        _require(item["state"] != "skipped" or _words(item.get("reason")),
                 "Every skipped criterion needs its reason in the report.")
        if item["live"]:
            environment = item.get("environment")
            _require(not contract["read_only"] and environment in contract["land_on"] and
                     inputs.get("deploy") == packet["landed"]["environment_reads"].get(environment),
                     "The live claim does not use its named environment's verified read.")
        if item["state"] == "done":
            identity = str(item["id"])
            reference = report_claims.get("criteria", {}).get(identity)
            check = _receipt(directory, reference, "criterion")
            _require(str(check.get("criterion_id")) == identity and check.get("head_commit") == packet["head_commit"] and
                     check.get("command") == criteria[identity]["command"] and check.get("exit_code") == 0,
                     "The done claim does not bind its exact criterion, command and candidate output.")
            _artifact(directory, check.get("output"))
    _require(report_file.read_text(encoding="utf-8") == render_report(report_claims),
             "The human report differs from its verified criterion claims.")


def _g5(directory, packet):
    checker, worker, contract = packet["checker"], packet["worker"], packet["contract"]
    _authenticated_checker(directory, packet)
    _artifact(directory, checker.get("verdict"))
    citations = checker.get("citations")
    _require(isinstance(citations, dict) and set(citations) == set(CORE_GATES),
             "The independent verdict must quote artifacts for G1 through G4.")
    for gate, citation in citations.items():
        _require(isinstance(citation, dict) and _words(citation.get("quote")),
                 f"The {gate} citation needs an artifact reference and an exact quote.")
        artifact = _artifact(directory, citation.get("artifact"))
        _require(citation["quote"].encode("utf-8") in artifact.read_bytes(),
                 f"The {gate} citation quote does not occur in its recorded artifact.")
    _require(checker.get("commit") == packet.get("head_commit") and checker.get("fresh_session") is True and
             checker.get("worker_transcript_read") is False and
             checker.get("clean_worktree") is True and _words(checker.get("session_id")) and
             checker["session_id"] != worker.get("session_id"), "A fresh independent rerun is required.")
    runs = checker.get("runs")
    _require(isinstance(runs, dict) and set(runs) == set(CORE_GATES),
             "Recorded checker runs for G1 through G4 are required.")
    for gate in CORE_GATES:
        _checker_run(directory, runs[gate], checker)
    if contract["high_risk"]:
        _require(checker.get("kind") == "owner", "High-risk work requires the owner's independent check.")
    else:
        _require(checker.get("kind") == "owner" or (
            _words(checker.get("provider")) and _words(worker.get("provider")) and
            checker["provider"] != worker["provider"]
        ), "Judgment needs a different provider or the owner.")


def inspect_ticket_validation(ticket_id, *, board_id=None, project_id=None):
    """Read one opted-in ticket packet and evaluate the gates in close order."""
    directory = ticket_evidence_dir(ticket_id)
    path = directory / "validation.json"
    if not path.exists():
        return None
    gates = dict.fromkeys((*CORE_GATES, "G5", "G6"), "pending")
    result = {"gates": gates, "state": "blocked", "stopped_at": "P0", "reason": "The ticket packet is invalid."}
    try:
        raw = path.read_bytes()
        packet = json.loads(raw)
        if isinstance(packet, dict) and packet.get("schema_version") == "run_evidence_v1":
            _require(packet.get("ticket_id") == ticket_id,
                     "The evidence packet belongs to a different ticket, board or project.")
            from .run_evidence import inspect_run_evidence_packet

            inspected = inspect_run_evidence_packet(packet, ticket_id=ticket_id)
            inspected["packet_sha256"] = hashlib.sha256(raw).hexdigest()
            return inspected
        _require(isinstance(packet, dict) and packet.get("ticket_id") == ticket_id and
                 (board_id is None or packet.get("board_id") == board_id) and
                 (project_id is None or packet.get("project_id") == project_id),
                 "The evidence packet belongs to a different ticket, board or project.")
        result["packet_sha256"] = hashlib.sha256(raw).hexdigest()
        result["run_status"] = packet.get("run_status")
        launch = packet.get("launch")
        if isinstance(launch, dict):
            result["execution_session_id"] = launch.get("session_id")
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return result
    try:
        _check_source_turn(directory, packet)
    except EvidenceMissing as exc:
        return _missing_result(result, "P0", exc)
    except KeyError as exc:
        return _field_missing(result, "P0", exc)
    except (OSError, TypeError, AttributeError) as exc:
        return {**result, "reason": f"The original turn evidence is unreadable or malformed ({type(exc).__name__}).",
                "needs_owner_decision": False}
    except ValueError as exc:
        return {**result, "state": "failed", "reason": str(exc)}
    try:
        _check_launch(directory, packet)
    except EvidenceMissing as exc:
        return _missing_result(result, "P0", exc)
    except KeyError as exc:
        return _field_missing(result, "P0", exc)
    except (OSError, TypeError, AttributeError) as exc:
        return {**result, "reason": f"The launch evidence is unreadable or malformed ({type(exc).__name__}).",
                "needs_owner_decision": False}
    except ValueError as exc:
        return {**result, "state": "failed", "reason": str(exc)}
    for gate, check in zip((*CORE_GATES, "G5"), (_g1, _g2, _g3, _g4, _g5), strict=True):
        try:
            check(directory, packet)
        except EvidenceMissing as exc:
            gates[gate] = "blocked"
            if isinstance(exc, LocalCandidateNeedsReplay):
                return {**_missing_result(result, gate, exc), "local_candidate_replay": True,
                        "remedy": "Replay the captured local criteria in an isolated checkout."}
            return _missing_result(result, gate, exc)
        except KeyError as exc:
            gates[gate] = "blocked"
            return _field_missing(result, gate, exc)
        except (OSError, TypeError, AttributeError) as exc:
            gates[gate] = "blocked"
            return {**result, "stopped_at": gate,
                    "reason": f"The {gate} evidence is unreadable or malformed ({type(exc).__name__}).",
                    "needs_owner_decision": False}
        except ValueError as exc:
            gates[gate] = "fail"
            result.update(state="failed", stopped_at=gate, reason=str(exc))
            break
        gates[gate] = "pass"
    else:
        result.update(state="ready_for_qa", stopped_at="G6", reason="")
    try:
        acceptance = _read_json(_acceptance_path(directory, result))
    except (OSError, ValueError):
        return result
    applicable_failure = result["stopped_at"] if result["state"] == "failed" else None
    if (acceptance.get("packet_sha256") != result["packet_sha256"] or
            acceptance.get("gate") != applicable_failure or not _words(acceptance.get("words")) or
            not _stamp(acceptance.get("accepted_at_utc")) or type(acceptance.get("turn_id")) is not int or
            result["run_status"] != "completed"):
        return result
    try:
        _authenticate_acceptance(packet, acceptance)
    except (OSError, KeyError, TypeError, ValueError):
        return {**result, "reason": "The acceptance does not match a persisted visible same-ticket owner turn."}
    gates["G6"] = "accepted_with_failure" if applicable_failure else "pass"
    return {**result, "state": "accepted_with_failure" if applicable_failure else "accepted",
            "acceptance": acceptance, "label": (
                f"Complete, accepted with {applicable_failure} failed" if applicable_failure else "Complete"
            )}


def record_ticket_acceptance(ticket_id, *, board_id, project_id, source_chat_id, turn, gate=None):
    """Record exact owner words from the linked ticket conversation; replay is idempotent."""
    result = inspect_ticket_validation(ticket_id, board_id=board_id, project_id=project_id)
    words = getattr(turn, "input", None)
    expected = f"Accept ticket #{ticket_id}" + (f" with {gate} failed" if gate else "")
    if (not source_chat_id or getattr(turn, "parent_id", None) != source_chat_id or
            getattr(turn, "is_hidden", False) or not _words(words) or words.strip() != expected):
        raise ValidationBlocked(f"The linked owner turn must explicitly say: {expected}")
    if result and result.get("acceptance", {}).get("turn_id") == turn.id and result["acceptance"]["gate"] == gate:
        return result
    if (not result or result.get("run_status") != "completed" or
            (gate is None and result["state"] != "ready_for_qa") or
            (gate is not None and not (result["state"] == "failed" and result["stopped_at"] == gate))):
        raise ValidationBlocked("There is no matching gate outcome to accept.")
    record = {"turn_id": turn.id, "words": words, "gate": gate, "accepted_at_utc": datetime.now(timezone.utc).isoformat(),
              "packet_sha256": result["packet_sha256"]}
    directory = ticket_evidence_dir(ticket_id)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as scratch:
        json.dump(record, scratch)
    temp = Path(scratch.name)
    try:
        from .evidence_files import replace_evidence_bytes

        target = _acceptance_path(directory, result)
        if target.exists():
            existing = inspect_ticket_validation(ticket_id, board_id=board_id, project_id=project_id)
            if existing and existing.get("acceptance", {}).get("turn_id") == turn.id and existing["acceptance"]["gate"] == gate:
                return existing
        replace_evidence_bytes(target, temp.read_bytes())
    finally:
        temp.unlink(missing_ok=True)
    return inspect_ticket_validation(ticket_id, board_id=board_id, project_id=project_id)


def require_validation_lane(ticket_id, lane, *, previous_lane=None, board_id=None, project_id=None, ticket=None):
    lane = str(lane or "").strip().lower()
    if lane not in _QA_NAMES | _COMPLETE_NAMES:
        return
    # T2 Atomic State Guard: block QA/Complete when the ticket carries an explicit non-completed run status
    if ticket is not None:
        raw_status = (
            ticket.get("last_run_status") if isinstance(ticket, dict)
            else getattr(ticket, "last_run_status", None)
        )
        ro_violated = bool(
            ticket.get("read_only_violated") if isinstance(ticket, dict)
            else getattr(ticket, "read_only_violated", False)
        )
        if raw_status is not None or ro_violated:
            from distr.core.kanban.state_guard import validate_lane_transition

            decision = validate_lane_transition(
                target_lane=lane,
                run_status=str(raw_status or ""),
                read_only_violated=ro_violated,
            )
            if not decision["allowed"]:
                raise ValidationBlocked(decision["message"])
    try:
        from distr.core.workspace_memory.state import closure_gate

        gate = closure_gate(ticket_id, project_id=project_id)
    except ValidationBlocked:
        raise
    except Exception:
        gate = {"ok": True, "missing": []}
    if not gate.get("ok"):
        missing = "; ".join(
            f"{item['claim']}" + (f" ({item['title']})" if item.get("title") else "")
            for item in gate.get("missing", [])[:5]
        )
        raise ValidationBlocked(
            f"Typed evidence gate: missing passed evidence for {missing}. "
            "Record measured evidence before moving this ticket."
        )
    try:
        from distr.core.trust.gate import trust_kernel_mode
        from distr.core.trust.receipts import load_receipts, verify_receipt_chain

        trust_mode = trust_kernel_mode()
        if trust_mode == "enforce":
            chain = verify_receipt_chain()
            if not chain.get("ok"):
                raise ValidationBlocked(
                    "Trust Receipt verification failed: " + "; ".join((chain.get("errors") or [])[:3])
                )
            rows = [
                row for row in load_receipts()
                if str(row.get("ticket_id") or "") == str(ticket_id)
            ]
            work_rows = [
                row for row in rows
                if row.get("event") in {"work_item_completed", "work_item_blocked"}
            ]
            if work_rows:
                latest = work_rows[-1]
                if latest.get("event") == "work_item_blocked":
                    payload = latest.get("payload") if isinstance(latest.get("payload"), dict) else {}
                    missing_acceptance = payload.get("acceptance_coverage", {}).get("missing") if isinstance(payload.get("acceptance_coverage"), dict) else []
                    detail = ", ".join(str(item) for item in missing_acceptance[:3]) if missing_acceptance else "WorkItem verification is blocked."
                    raise ValidationBlocked(f"Trust verification blocked completion: {detail}")
    except ValidationBlocked:
        raise
    except Exception as exc:
        raise ValidationBlocked(
            f"Trust Receipt verification could not be completed ({type(exc).__name__})."
        ) from exc
    from .released_evidence import read_verified_release

    scope = {"board_id": board_id, "project_id": project_id}
    if read_verified_release(ticket, **scope) or (
        lane in _QA_NAMES and read_verified_release(ticket, **scope, target="qa")
    ):
        return True
    result = inspect_ticket_validation(ticket_id, board_id=board_id, project_id=project_id)
    if result is None:
        from .run_evidence import ensure_canonical_evidence_packet, ticket_is_protected_closeout

        if not ticket_is_protected_closeout(ticket):
            built = ensure_canonical_evidence_packet(
                ticket_id, ticket=ticket, board_id=board_id, project_id=project_id,
            )
            if built is not None:
                result = inspect_ticket_validation(ticket_id, board_id=board_id, project_id=project_id)
    if result is None:
        from distr.core.intent_scope import requests_read_only_run

        # Missing metadata is not evidence that implementation work is read-only.
        notes = _ticket_attr(ticket, "context_notes", None)
        try:
            notes = json.loads(notes or "{}") if isinstance(notes, str) else notes or {}
        except ValueError:
            notes = {}
        contract = notes.get("contract", {}) if isinstance(notes, dict) else {}
        policy = notes.get("requested_execution_policy", {}) if isinstance(notes, dict) else {}
        source = notes.get("source_request", {}) if isinstance(notes, dict) else {}
        contract = contract if isinstance(contract, dict) else {}
        policy = policy if isinstance(policy, dict) else {}
        original_request = source.get("source_request_quote") if isinstance(source, dict) else None
        # Evidence and progress notes are appended to the description.
        # They cannot change the scope of the original request.
        request_text = original_request if _words(original_request) else _ticket_attr(ticket, "title", "")
        implementation = any(contract.get(key) is True or notes.get(key) is True
                             for key in ("defect", "code_change")) if isinstance(notes, dict) else False
        if not implementation and (
            contract.get("read_only") is True
            or policy.get("read_only") is True
            or requests_read_only_run(request_text)
        ):
            return
        source_turn_id = str((source or {}).get("source_turn_id") or "") if isinstance(source, dict) else ""
        source_provider = str(_ticket_attr(ticket, "source_provider", "") or "").strip().lower()
        if not implementation and (
            source_turn_id.startswith("ui:/telegram/proposal/approve:")
            or source_provider in _INCOMING_CHANNEL_PROVIDERS
        ):
            # Incoming channel and proposal tickets run through T2 state_guard,
            # the typed evidence gate (closure_gate), and trust receipts above;
            # they do not carry a board canonical contract.
            return
        raise ValidationBlocked("G1: Implementation close-out requires a canonical evidence packet.")
    if result["state"] == "accepted_with_failure":
        from .closeout import rerun_closeout
        from .judgment import ensure_judgment
        from .landing_actions import authenticate_actions

        directory = ticket_evidence_dir(ticket_id)
        packet = _read_json(directory / "validation.json")
        accepted_gate = result["acceptance"]["gate"]
        try:
            _check_trusted_launch(directory, packet)
            authenticate_actions(directory, packet)
            try:
                rerun_closeout(directory, packet)
            except ValidationBlocked as exc:
                if getattr(exc, "gate", None) != accepted_gate:
                    raise
            else:
                try:
                    ensure_judgment(directory, packet)
                except ValidationBlocked:
                    if accepted_gate != "G5":
                        raise
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise ValidationBlocked(f"Accepted failure still requires trusted launch and scoped action evidence: {exc}") from exc
    if result.get("packet_kind") == "run_evidence" and lane in _QA_NAMES and result["state"] == "ready_for_qa":
        return True
    replay_local = lane in _QA_NAMES and result.get("local_candidate_replay") is True
    if result["state"] in {"ready_for_qa", "accepted"} or result["stopped_at"] == "G5" or replay_local:
        from distr.core.kanban.closeout import rerun_closeout
        from distr.core.kanban.judgment import ensure_judgment

        directory = ticket_evidence_dir(ticket_id)
        path = directory / "validation.json"
        try:
            original = path.read_bytes()
            packet = json.loads(original)
            _check_trusted_launch(directory, packet)
            rerun_closeout(directory, packet)
            ensure_judgment(directory, packet)
            if packet != json.loads(original):
                if path.read_bytes() != original:
                    raise ValidationBlocked("The canonical packet changed during close-out.")
                with NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as output:
                    json.dump(packet, output)
                temporary = Path(output.name)
                try:
                    os.replace(temporary, path)
                finally:
                    temporary.unlink(missing_ok=True)
            result = inspect_ticket_validation(ticket_id, board_id=board_id, project_id=project_id)
        except (EvidenceMissing, OSError, KeyError, TypeError, ValueError) as exc:
            raise ValidationBlocked(f"Independent close-out: {exc}") from exc
    if lane in _QA_NAMES and result["state"] in {"ready_for_qa", "accepted"}:
        return True
    if lane in _COMPLETE_NAMES:
        previous = str(previous_lane or "").strip().lower()
        if previous in _QA_NAMES and result["state"] == "accepted":
            return
        if previous not in {"backlog", "to do", "todo", "queued"} and result["state"] == "accepted_with_failure":
            return
    raise ValidationBlocked(f"{result['stopped_at']}: {result['reason'] or 'A scoped owner acceptance is required.'}")
