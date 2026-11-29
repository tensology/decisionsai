"""Independent close-out evidence for local Development tickets."""
from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

CORE_GATES = ("G1", "G2", "G3", "G4")
_QA_NAMES = {"qa", "qa / assess", "qa/assess", "review", "testing"}
_COMPLETE_NAMES = {"complete", "completed", "closed", "done", "shipped"}
_COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


class ValidationBlocked(ValueError):
    """The requested transition has no independent evidence or acceptance."""


class EvidenceMissing(ValueError):
    pass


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
        raise EvidenceMissing("A recorded artifact is unreachable or has changed.") from exc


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
        _require(type(turn.get("chat_id")) is int and turn["chat_id"] > 0 and turn["chat_id"] == source.get("chat_id"),
                 "The native source turn does not belong to the named conversation.")
    _require(role == "user" and (type(turn_id) is int or _words(turn_id)) and str(turn_id) == str(source.get("turn_id"))
             and _words(text) and text.encode() == transcript and bool(verbatim) and verbatim in transcript,
             "The request quote and source turn could not be matched.")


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
    _require(all(type(value) is int and value > 0 for value in (turn_id, thread_id)),
             "The linked session has no Development thread or user turn.")
    same_turn = [row for row in sessions if row["chat_id"] == thread_id and row["turn_id"] == turn_id]
    _require(launch.get("single_dispatch") is True and len(same_turn) == 1,
             "The Development turn did not have exactly one execution session.")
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


def _g2(directory, packet):
    contract = packet["contract"]
    if contract["read_only"]:
        return
    proof = packet["proof"]
    _require(all(_commit(packet.get(key)) for key in ("base_commit", "head_commit")) and
             packet["base_commit"] != packet["head_commit"] and _words(packet.get("branch")),
             "An exact base, distinct head and branch are required.")
    for key in ("diff", "status_before", "status_after"):
        _artifact(directory, proof.get(key))
    _require(proof.get("unrelated_edits_preserved") is True and proof.get("scope_matches") is True,
             "The checker found scope drift or unrelated edits.")
    if not isinstance(proof.get("backups"), list):
        raise EvidenceMissing("The checker did not list required backups.")
    for backup in proof["backups"]:
        _artifact(directory, backup)
    if contract["defect"]:
        baseline, fixed = proof["before_reproduction"], proof["after_reproduction"]
        for record in (baseline, fixed):
            _artifact(directory, record.get("output"))
            _require(_stamp(record.get("captured_at_utc")) and _words(record.get("command")),
                     "A reproduction command and capture time are required.")
        _require(baseline["commit"] == packet["base_commit"] and fixed["commit"] == packet["head_commit"] and
                 baseline["environment"] == fixed["environment"] and
                 baseline["environment"] in contract["environments"] and baseline["environment_kind"] in {"dev", "staging"} and
                 fixed["environment_kind"] == baseline["environment_kind"] and baseline["command"] == fixed["command"] and
                 baseline["result"] == "fail" and fixed["result"] == "pass",
                 "The same reproduction must fail on the base and pass on the fix in dev or staging.")
    tests = _receipt(directory, proof.get("revert_check"), "revert_test", require_pass=False)
    _require(tests.get("base_commit") == packet["base_commit"] and tests.get("fix_commit") == packet["head_commit"],
             "The revert check belongs to different commits.")
    relevant = tests.get("relevant_test_files")
    _require(isinstance(relevant, list) and bool(relevant) and all(map(_words, relevant))
             and type(tests.get("suite_total")) is int and len(relevant) == tests["suite_total"],
             "The revert check does not identify the relevant test suite.")
    _require(tests.get("suite_passed") is True, "The relevant test suite failed on the candidate commit.")
    witnesses = tests.get("named_failed_when_reverted")
    _require(isinstance(witnesses, list) and bool(witnesses) and all(map(_words, witnesses)),
             "No named test was shown to pass on the candidate and fail on revert.")
    _require(tests.get("result") == "pass", "The revert check result conflicts with its evidence.")
    if contract["visual"]:
        captures = proof.get("captures")
        if not captures:
            raise EvidenceMissing("The visual capture is missing.")
        for capture in captures:
            _artifact(directory, capture.get("image"))
            _require(capture.get("commit") == packet["head_commit"] and _stamp(capture.get("captured_at_utc")) and
                     all(type(capture.get(key)) is int and capture[key] > 0 for key in ("width", "height")) and
                     _words(capture.get("comparison")) and capture.get("reviewed") is True,
                     "Each capture must be reviewed and identify its exact build and resolution.")
            if "fidelity_threshold" in contract or "score" in capture:
                _require(_words(capture.get("scorer")) and
                         type(capture.get("score")) in (int, float) and
                         type(contract.get("fidelity_threshold")) in (int, float) and
                         capture["score"] > contract["fidelity_threshold"], "The fidelity threshold was not met.")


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
    for env in contract["land_on"]:
        read = _receipt(directory, landed.get("environment_reads", {}).get(env), "live_deploy")
        _require(read.get("env") == env and read.get("main_head") == repo["main_head"] and read.get("match") is True and
                 _stamp(read.get("read_at_utc")) and _commit(read.get("deployed_commit")) and
                 (read["deployed_commit"] == repo["main_head"] or
                  (read.get("descendant") is True and read.get("contains_fix") is True)),
                 "The named environment does not prove the same main and fix.")
    if landed.get("drift_found") is True:
        _artifact(directory, landed.get("reconciliation"))


def _claims_inputs(directory, packet):
    inputs = packet["report"]["inputs"]
    files = {key: _artifact(directory, inputs[key]) for key in ("claims", "ancestry", "run")}
    receipt = inputs.get("deploy")
    if receipt is None and packet["contract"]["land_on"]:
        raise EvidenceMissing("The deployment claim needs a recorded environment read.")
    return {**files, "deploy": _artifact(directory, receipt) if receipt is not None else None}


def _g4(directory, packet):
    report = packet["report"]
    contract = packet["contract"]
    _require(packet.get("run_status") == "completed", "The run is incomplete.")
    _artifact(directory, report.get("artifact"))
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
    if any(item["live"] for item in items):
        _require(not contract["read_only"] and any(
            inputs.get("deploy") == packet["landed"]["environment_reads"][env] for env in contract["land_on"]
        ), "The live claim does not use one of this ticket's verified environment reads.")


def _g5(directory, packet):
    checker, worker, contract = packet["checker"], packet["worker"], packet["contract"]
    _artifact(directory, checker.get("verdict"))
    citations = checker.get("citations")
    _require(isinstance(citations, dict) and set(citations) == set(CORE_GATES) and all(map(_words, citations.values())),
             "The independent verdict must quote artifacts for G1 through G4.")
    _require(checker.get("commit") == packet.get("head_commit") and checker.get("fresh_session") is True and
             checker.get("worker_transcript_read") is False and checker.get("mechanical_checks_rerun") is True and
             checker.get("clean_worktree") is True and _words(checker.get("session_id")) and
             checker["session_id"] != worker.get("session_id"), "A fresh independent rerun is required.")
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
        _require(isinstance(packet, dict) and packet.get("ticket_id") == ticket_id and
                 (board_id is None or packet.get("board_id") == board_id) and
                 (project_id is None or packet.get("project_id") == project_id),
                 "The evidence packet belongs to a different ticket, board or project.")
        result["packet_sha256"] = hashlib.sha256(raw).hexdigest()
        result["run_status"] = packet.get("run_status")
    except (OSError, ValueError, KeyError, AttributeError, TypeError):
        return result
    try:
        _check_source_turn(directory, packet)
    except (EvidenceMissing, OSError, KeyError, TypeError, AttributeError):
        return {**result, "reason": "The original user turn record or quote is unavailable."}
    except ValueError as exc:
        return {**result, "state": "failed", "reason": str(exc)}
    try:
        _check_launch(directory, packet)
    except (EvidenceMissing, OSError, KeyError, TypeError, AttributeError):
        return {**result, "reason": "The session, lane or timer launch evidence is unavailable."}
    except ValueError as exc:
        return {**result, "state": "failed", "reason": str(exc)}
    for gate, check in zip((*CORE_GATES, "G5"), (_g1, _g2, _g3, _g4, _g5), strict=True):
        try:
            check(directory, packet)
        except EvidenceMissing as exc:
            gates[gate] = "blocked"
            return {**result, "stopped_at": gate, "reason": str(exc)}
        except (OSError, KeyError, TypeError, AttributeError):
            gates[gate] = "blocked"
            return {**result, "stopped_at": gate, "reason": "Required independent evidence is missing or unreachable."}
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
        os.link(temp, _acceptance_path(directory, result))
    except FileExistsError as exc:
        existing = inspect_ticket_validation(ticket_id, board_id=board_id, project_id=project_id)
        if existing and existing.get("acceptance", {}).get("turn_id") == turn.id and existing["acceptance"]["gate"] == gate:
            return existing
        raise ValidationBlocked("This packet already has an immutable acceptance record.") from exc
    finally:
        temp.unlink()
    return inspect_ticket_validation(ticket_id, board_id=board_id, project_id=project_id)


def require_validation_lane(ticket_id, lane, *, previous_lane=None, board_id=None, project_id=None):
    lane = str(lane or "").strip().lower()
    if lane not in _QA_NAMES | _COMPLETE_NAMES:
        return
    result = inspect_ticket_validation(ticket_id, board_id=board_id, project_id=project_id)
    if result is None:
        return
    if lane in _QA_NAMES and result["state"] in {"ready_for_qa", "accepted"}:
        return
    if lane in _COMPLETE_NAMES:
        previous = str(previous_lane or "").strip().lower()
        if previous in _QA_NAMES and result["state"] == "accepted":
            return
        if previous not in {"backlog", "to do", "todo", "queued"} and result["state"] == "accepted_with_failure":
            return
    raise ValidationBlocked(f"{result['stopped_at']}: {result['reason'] or 'A scoped owner acceptance is required.'}")
