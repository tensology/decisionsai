import hashlib
import json
import shlex
import subprocess
import sys
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace

import pytest

from distr.core.kanban.validation import (
    ValidationBlocked,
    inspect_ticket_validation,
    record_ticket_acceptance,
    render_report,
    require_validation_lane,
)
from tests.core.test_enforcement_scripts import repository, run_script

BASE = "a" * 40
FIX = "b" * 40
MAIN = "c" * 40
NOW = "2026-01-01T00:00:00+00:00"


@pytest.fixture
def evidence(tmp_path, monkeypatch):
    # Canonical gate fixtures supply trusted application provenance separately;
    # production cannot authenticate worker-populated flags with these stubs.
    monkeypatch.setattr("distr.core.kanban.validation._authenticated_checker", lambda *args: None)
    monkeypatch.setattr("distr.core.kanban.validation._authenticate_acceptance", lambda *args: None)
    monkeypatch.setattr("distr.core.kanban.validation._authenticated_mechanical", lambda *args: None)
    monkeypatch.setattr("distr.core.kanban.validation._check_trusted_launch", lambda *args: None)
    monkeypatch.setattr("distr.core.kanban.validation._check_actual_change", lambda *args: None)
    monkeypatch.setattr("distr.core.kanban.validation._authenticate_reproduction", lambda *args: None)
    monkeypatch.setattr("distr.core.kanban.validation._authenticate_capture", lambda *args: None)
    monkeypatch.setattr("distr.core.kanban.landing_actions.authenticate_actions", lambda *args: None)
    monkeypatch.setattr("distr.core.kanban.closeout.rerun_closeout", lambda *args: None)
    monkeypatch.setattr("distr.core.kanban.judgment.ensure_judgment", lambda directory, packet: packet)
    monkeypatch.setenv("DECISIONS_EVIDENCE_DIR", str(tmp_path))
    root = tmp_path / "335"
    root.mkdir()

    def artifact(name, body="recorded result"):
        path = root / name
        contents = json.dumps(body).encode() if isinstance(body, dict) else body.encode()
        path.write_bytes(contents)
        return {"file": name, "sha256": hashlib.sha256(contents).hexdigest()}

    def receipt(check, **fields):
        return artifact(check + ".json", {"check": check, "result": "pass", "timestamp_utc": NOW, **fields})

    runtime = {
        "ticket_id": 335,
        "sessions": [{
            "id": 6, "ticket_id": 335, "board_id": 2, "project_id": 7, "chat_id": 42, "turn_id": 15,
            "started_at": NOW, "completed_at": "2026-01-01T00:00:12+00:00",
        }],
        "observed_start": {"session_id": 6, "thread_id": 42, "lane": "In Progress", "timer_seconds": [1, 9]},
        "lane_changes": [{"to_lane": "In Progress", "created_at": "2026-01-01T00:00:01+00:00"}],
        "timer_entries": [{
            "chat_id": 42, "seconds": 12, "started_at": NOW, "ended_at": "2026-01-01T00:00:12+00:00",
        }],
    }
    packet = {
        "ticket_id": 335, "board_id": 2, "project_id": 7, "branch": "fix-example",
        "base_commit": BASE, "head_commit": FIX, "run_status": "completed",
        "launch": {
            "lane_history": artifact("lane.json"), "runtime": artifact("runtime.json", runtime),
            "session_id": 6, "timer_delta_seconds": 8, "single_dispatch": True,
        },
        "source": {
            "turn_id": "15", "chat_id": 42, "quote": artifact("quote", "Fix the widget."),
            "transcript": artifact("turn", "Fix the widget."),
            "turn_record": artifact("turn-record.json", {
                "turn_id": 15, "chat_id": 42, "role": "user", "input": "Fix the widget.",
            }),
        },
        "contract": {
            "scope": "widget", "constraints": "local fixture", "defect": True, "visual": True, "high_risk": False,
            "read_only": False, "environments": ["dev"], "land_on": ["dev"], "fidelity_threshold": .75,
            "criteria": {"1": {"observable": "widget appears", "command": "verify widget"}},
        },
        "proof": {
            "diff": artifact("diff"), "status_before": artifact("status-before"), "status_after": artifact("status-after"),
            "unrelated_edits_preserved": True, "scope_matches": True, "backups": [],
            "before_reproduction": {"commit": BASE, "environment": "dev", "environment_kind": "dev", "command": "verify widget",
                                    "captured_at_utc": NOW, "result": "fail", "output": artifact("before")},
            "after_reproduction": {"commit": FIX, "environment": "dev", "environment_kind": "dev", "command": "verify widget",
                                   "captured_at_utc": NOW, "result": "pass", "output": artifact("after")},
            "revert_check": receipt("revert_test", base_commit=BASE, fix_commit=FIX, suite_total=1, suite_passed=True,
                                    relevant_test_files=["widget_test.py"], suite_test_names=["widget_test.py::test_widget"], named_failed_when_reverted=["widget_test.py::test_widget"]),
            "captures": [{"image": artifact("image"), "commit": FIX, "captured_at_utc": NOW,
                          "width": 768, "height": 1024, "comparison": "dev", "reviewed": True, "scorer": "render_score.py", "score": .8}],
        },
        "landed": {
            "ancestry": receipt("ancestry", fix_commit=FIX, main_head=MAIN, is_ancestor=True),
            "environment_reads": {"dev": receipt("live_deploy", env="dev", main_head=MAIN, match=True,
                                               deployed_commit=MAIN, read_at_utc=NOW)},
        },
        "worker": {"session_id": "6", "provider": "worker"},
        "checker": {"kind": "model", "provider": "checker", "session_id": "check-73", "verdict": artifact("verdict"),
                    "commit": FIX, "fresh_session": True, "worker_transcript_read": False, "mechanical_checks_rerun": True,
                    "clean_worktree": True, "citations": {
                        gate: {"artifact": artifact(f"citation-{gate}.txt", f"{gate} independently checked fixture output"),
                               "quote": f"{gate} independently checked fixture output"}
                        for gate in ("G1", "G2", "G3", "G4")
                    }},
    }
    packet["proof"]["captures"][0]["checker_run"] = receipt(
        "checker_run", command="inspect capture", exit_code=0, checker_identity="check-73",
        artifact_sha256=packet["proof"]["captures"][0]["image"]["sha256"],
    )
    packet["checker"]["runs"] = {
        gate: artifact(f"checker-{gate}.json", {
            "check": "checker_run", "result": "pass", "timestamp_utc": NOW,
            "command": f"verify {gate}", "exit_code": 0, "checker_identity": "check-73",
        }) for gate in ("G1", "G2", "G3", "G4")
    }
    packet["contract"]["literal_check"] = receipt(
        "literals", quote_sha256=packet["source"]["quote"]["sha256"],
        transcript_sha256=packet["source"]["transcript"]["sha256"], quote_in_transcript=True,
    )
    criterion = receipt("criterion", criterion_id="1", head_commit=FIX, command="verify widget", exit_code=0,
                        output=artifact("criterion-output", "widget appears"))
    inputs = {
        "claims": artifact("report-claims.json", {"status": "complete", "criteria": {"1": criterion},
            "items": [{"id": "1", "state": "done", "live": True, "environment": "dev"}]}),
        "ancestry": packet["landed"]["ancestry"], "deploy": packet["landed"]["environment_reads"]["dev"],
        "run": artifact("run.json", {"run_status": "completed"}),
    }
    packet["report"] = {
        "artifact": artifact("report", render_report(
            json.loads((root / inputs["claims"]["file"]).read_bytes()))), "inputs": inputs,
        "claims_check": receipt("claims", run_status="completed", contradictions=[],
                                input_sha256={key: ref["sha256"] for key, ref in inputs.items()}),
    }

    def persist():
        (root / "validation.json").write_text(json.dumps(packet), encoding="utf8")

    persist()
    return root, packet, persist, receipt


def owner_turn(words, chat_id=73):
    return SimpleNamespace(id=74, parent_id=chat_id, input=words, is_hidden=False)


def accept(turn, gate=None):
    return record_ticket_acceptance(335, board_id=2, project_id=7, source_chat_id=73, turn=turn, gate=gate)


@pytest.mark.parametrize(("field", "value"), [("turn_id", 16), ("chat_id", 43), ("role", "assistant")])
def test_p0_rejects_matching_words_from_a_different_source_turn(evidence, field, value):
    root, packet, persist, _ = evidence
    reference = packet["source"]["turn_record"]
    source = root / reference["file"]
    record = json.loads(source.read_bytes())
    record[field] = value
    contents = json.dumps(record).encode()
    source.write_bytes(contents)
    reference["sha256"] = hashlib.sha256(contents).hexdigest()
    persist()

    verdict = inspect_ticket_validation(335)
    assert verdict["state"] == "failed"
    assert verdict["stopped_at"] == "P0"
    assert verdict["gates"]["G1"] == "pending"


@pytest.mark.parametrize("problem, reason", [
    ("duplicate", "exactly one execution session"),
    ("late_session", "move to In Progress did not occur"),
    ("late_timer", "timer was not running"),
    ("wrong_scope", "linked session belongs to another"),
    ("wrong_thread", "observed timer did not advance"),
])
def test_p0_stops_before_g1_when_launch_evidence_disagrees(evidence, problem, reason):
    root, packet, persist, _ = evidence
    reference = packet["launch"]["runtime"]
    source = root / reference["file"]
    receipt = json.loads(source.read_bytes())
    if problem == "duplicate":
        receipt["sessions"].append({**receipt["sessions"][0], "id": 7})
    elif problem == "late_session":
        receipt["sessions"][0]["started_at"] = "2026-01-01T00:00:02+00:00"
    elif problem == "late_timer":
        receipt["timer_entries"][0]["started_at"] = "2026-01-01T00:00:02+00:00"
    elif problem == "wrong_scope":
        receipt["sessions"][0]["project_id"] = 8
    else:
        receipt["observed_start"]["thread_id"] = 43
    raw = json.dumps(receipt).encode()
    source.write_bytes(raw)
    reference["sha256"] = hashlib.sha256(raw).hexdigest()
    persist()
    result = inspect_ticket_validation(335)
    assert result["state"] == "failed"
    assert result["stopped_at"] == "P0"
    assert result["gates"]["G1"] == "pending"
    assert reason in result["reason"]


@pytest.mark.parametrize("changes, reason", [
    ({"fix_commit": MAIN}, "The revert check belongs to different commits."),
    ({"suite_passed": False}, "The relevant test suite failed on the candidate commit."),
    ({"named_failed_when_reverted": []}, "No named test was shown to pass on the candidate and fail on revert."),
    ({}, "The revert check result conflicts with its evidence."),
])
def test_revert_failure_reports_the_specific_reason(evidence, changes, reason):
    _, packet, persist, receipt = evidence
    fields = {
        "result": "fail", "base_commit": BASE, "fix_commit": FIX, "suite_total": 1,
        "suite_passed": True, "relevant_test_files": ["widget_test.py"],
        "named_failed_when_reverted": ["widget_test.py::test_widget"], "suite_test_names": ["widget_test.py::test_widget"], **changes,
    }
    packet["proof"]["revert_check"] = receipt("revert_test", **fields)
    persist()
    verdict = inspect_ticket_validation(335)
    assert verdict["state"] == "failed"
    assert verdict["stopped_at"] == "G2"
    assert verdict["reason"] == reason


def test_ancestry_failure_reports_that_the_candidate_is_outside_main(evidence):
    _, packet, persist, receipt = evidence
    packet["landed"]["ancestry"] = receipt(
        "ancestry", result="fail", fix_commit=FIX, main_head=MAIN, is_ancestor=False,
    )
    persist()
    verdict = inspect_ticket_validation(335)
    assert verdict["state"] == "failed"
    assert verdict["stopped_at"] == "G3"
    assert verdict["reason"] == "The candidate is outside origin/main ancestry."


def test_no_deploy_ticket_can_reach_qa_without_a_live_receipt(evidence):
    root, packet, persist, _ = evidence
    packet["contract"]["land_on"] = []
    packet["landed"]["environment_reads"] = {}
    report = packet["report"]
    inputs = report["inputs"]
    inputs.pop("deploy")
    payload = {"status": "complete", "criteria": json.loads((root / inputs["claims"]["file"]).read_bytes())["criteria"],
               "items": [{"id": "1", "state": "done", "live": False}]}
    claims_file = root / inputs["claims"]["file"]
    claims_file.write_text(json.dumps(payload))
    inputs["claims"]["sha256"] = hashlib.sha256(claims_file.read_bytes()).hexdigest()
    output_file = root / report["artifact"]["file"]
    output_file.write_text(render_report(payload))
    report["artifact"]["sha256"] = hashlib.sha256(output_file.read_bytes()).hexdigest()
    claims_result = run_script(5, (
        claims_file, root / inputs["ancestry"]["file"], "-", root / inputs["run"]["file"],
    ), 0)
    receipt_file = root / report["claims_check"]["file"]
    receipt_file.write_text(json.dumps(claims_result))
    report["claims_check"]["sha256"] = hashlib.sha256(receipt_file.read_bytes()).hexdigest()
    persist()

    verdict = inspect_ticket_validation(335)
    assert verdict["gates"]["G3"] == verdict["gates"]["G4"] == "pass"
    assert verdict["state"] == "ready_for_qa"


def test_daily_review_replays_gates_and_counts_false_pass_once(evidence, repository, tmp_path, monkeypatch):
    from distr.core.mempalace.selfimprove import review_gates

    directory, packet, persist, receipt = evidence
    checkout, base, fix, _ = repository
    # This review integration isolates actual suite and claim-script replay.
    # Defect reproduction and trusted launch lookup have their own auth tests.
    packet["contract"]["defect"] = False
    monkeypatch.setattr(review_gates, "_trusted_repository", lambda packet: str(checkout))
    packet.update(base_commit=base, head_commit=fix)
    packet["proof"]["before_reproduction"]["commit"] = base
    packet["proof"]["after_reproduction"]["commit"] = fix
    packet["proof"]["captures"][0]["commit"] = fix
    packet["proof"]["revert_check"] = receipt(
        "revert_test", base_commit=base, fix_commit=fix, suite_total=1, suite_passed=True,
        relevant_test_files=["test_example.py"], suite_test_names=["test_example.py::test_fix"], named_failed_when_reverted=["test_example.py::test_fix"],
    )
    packet["landed"]["ancestry"] = receipt("ancestry", fix_commit=fix, main_head=fix, is_ancestor=True)
    packet["report"]["inputs"]["ancestry"] = packet["landed"]["ancestry"]
    packet["contract"]["land_on"] = []
    packet["checker"]["provider"] = "openai"
    # Attach a hash-valid stop receipt. Replaying the real claims script must
    # reject the historical Completed report despite the saved passing verdict.
    raw = b'{"run_status":"cancelled"}'
    (directory / "run.json").write_bytes(raw)
    packet["report"]["inputs"]["run"]["sha256"] = hashlib.sha256(raw).hexdigest()
    local_config = tmp_path / "self-improve"
    local_config.mkdir()
    # Spec 03 item 6a: replay the canonical recorded checker commands.
    import shlex
    from distr.core.kanban.validation import record_checker_run
    completed = subprocess.CompletedProcess([], 0, "{}", "")
    packet["checker"]["runs"]["G2"] = record_checker_run(directory, shlex.join([
        sys.executable, "scripts/enforce_3_revert_test.py", str(checkout), base, fix,
        "--test-cmd", f"{sys.executable} -m pytest -q {{tests}}", "--named-test", "test_example.py::test_fix",
    ]), completed, "check-73")
    packet["checker"]["runs"]["G3"] = record_checker_run(directory, shlex.join([
        sys.executable, "scripts/enforce_1_ancestry.py", str(checkout), fix,
    ]), completed, "check-73")
    persist()
    real_script = review_gates._script
    checks = []

    def script(name, arguments, timeout, **kwargs):
        checks.append((name, arguments))
        return real_script(name, arguments, timeout, **kwargs)

    monkeypatch.setattr(review_gates, "_script", script)
    def lane_event(ticket, lane):
        return {"fields": {"ticket_id": ticket, "to_lane": lane}, "ref": "db:kanban_ticket_lane_history:7"}

    lane = lane_event(335, "QA")
    results = review_gates.review([lane, lane_event(335, "Complete"), lane_event(10, "Backlog")], local_config)
    assert [(row["gate"], row["result"]) for row in results] == [("G2", "pass"), ("G3", "pass"), ("G4", "fail")]
    assert [name for name, _ in checks] == [
        "enforce_3_revert_test.py", "enforce_1_ancestry.py", "enforce_5_claims.py",
    ]
    assert checks[0][1][1:3] == [base, fix]
    assert review_gates.findings(results)[0]["title"] == "Ticket #335 G4 false pass (openai)"
    state = {}
    assert review_gates.record_counts(state, "2026-01-01", results) == {"openai": 1}
    assert review_gates.record_counts(state, "2026-01-01", results) == {"openai": 1}

    checks.clear()
    packet["checker"]["runs"].pop("G2")
    packet["checker"]["runs"].pop("G3")
    persist()
    results = review_gates.review([lane], local_config)
    assert [(row["gate"], row["result"]) for row in results] == [
        ("G2", "blocked"), ("G3", "blocked"), ("G4", "fail"),
    ]
    assert [name for name, _ in checks] == ["enforce_5_claims.py"]


def test_green_packet_needs_one_scoped_owner_acceptance(evidence):
    assert inspect_ticket_validation(335)["state"] == "ready_for_qa"
    require_validation_lane(335, "QA")
    with pytest.raises(ValidationBlocked):
        require_validation_lane(335, "Complete", previous_lane="QA")
    with pytest.raises(ValidationBlocked):
        accept(owner_turn("Accept ticket #335", chat_id=80))
    turn = owner_turn("Accept ticket #335")
    first = accept(turn)
    retry = accept(turn)
    assert first == retry and first["gates"]["G6"] == "pass"
    require_validation_lane(335, "Complete", previous_lane="QA")
    with pytest.raises(ValidationBlocked):
        require_validation_lane(335, "Complete", previous_lane="Backlog")


def test_g3_cannot_be_inferred_from_tests_and_override_preserves_failure(evidence):
    root, packet, persist, receipt = evidence
    packet["landed"]["ancestry"] = receipt("ancestry", result="fail", fix_commit=FIX, main_head=MAIN, is_ancestor=False)
    persist()
    result = inspect_ticket_validation(335)
    assert result["gates"] == {"G1": "pass", "G2": "pass", "G3": "fail", "G4": "pending", "G5": "pending", "G6": "pending"}
    for gate in (None, "G2"):
        with pytest.raises(ValidationBlocked):
            accept(owner_turn("Accept ticket #335" if gate is None else "Accept ticket #335 with G2 failed"), gate)
    with pytest.raises(ValidationBlocked):
        require_validation_lane(335, "QA")
    result = accept(owner_turn("Accept ticket #335 with G3 failed"), "G3")
    assert result["label"] == "Complete, accepted with G3 failed"
    assert result["gates"]["G3"] == "fail" and result["gates"]["G6"] == "accepted_with_failure"
    assert (root / f"validation-acceptance-{result['packet_sha256']}.json").is_file()
    require_validation_lane(335, "Complete", previous_lane="In Progress")
    packet["worker"]["session_id"] = "new work"
    persist()
    with pytest.raises(ValidationBlocked):
        require_validation_lane(335, "Complete", previous_lane="In Progress")


def test_missing_evidence_and_same_provider_never_pass(evidence):
    root, packet, persist, _ = evidence
    (root / "verdict").unlink()
    result = inspect_ticket_validation(335)
    assert result["state"] == "blocked" and result["stopped_at"] == "G5"
    (root / "verdict").write_text("recorded result", encoding="utf8")
    packet["checker"]["provider"] = "worker"
    persist()
    result = inspect_ticket_validation(335)
    assert result["state"] == "failed" and result["stopped_at"] == "G5"


@pytest.mark.parametrize("case", ["incomplete", "not-done", "unrelated-deploy"])
def test_g4_rejects_incomplete_reports_and_unrelated_deploy_receipts(evidence, case):
    root, packet, persist, receipt = evidence
    report = packet["report"]
    inputs = report["inputs"]
    if case == "unrelated-deploy":
        foreign = {"check": "live_deploy", "result": "pass", "timestamp_utc": NOW, "env": "other",
                   "main_head": MAIN, "match": True, "deployed_commit": MAIN, "read_at_utc": NOW}
        contents = json.dumps(foreign).encode()
        (root / "other-deploy.json").write_bytes(contents)
        inputs["deploy"] = {"file": "other-deploy.json", "sha256": hashlib.sha256(contents).hexdigest()}
    else:
        contents = json.dumps({"status": "INCOMPLETE" if case == "incomplete" else "complete",
                               "items": [{"id": "1", "state": "not-done", "live": False}]}).encode()
        (root / inputs["claims"]["file"]).write_bytes(contents)
        inputs["claims"]["sha256"] = hashlib.sha256(contents).hexdigest()
    report["claims_check"] = receipt("claims", run_status="completed", contradictions=[],
                                     input_sha256={key: ref["sha256"] for key, ref in inputs.items()})
    persist()
    result = inspect_ticket_validation(335)
    assert result["stopped_at"] == "G4"
    assert result["gates"]["G4"] == "fail"
    with pytest.raises(ValidationBlocked):
        require_validation_lane(335, "QA")


def test_incomplete_and_read_only_gating(evidence):
    root, packet, persist, receipt = evidence
    packet["run_status"] = "interrupted"
    persist()
    assert inspect_ticket_validation(335)["stopped_at"] == "G4"
    with pytest.raises(ValidationBlocked):
        accept(owner_turn("Accept ticket #335 with G4 failed"), "G4")
    packet["contract"]["read_only"] = True
    packet["contract"]["land_on"] = []
    packet.pop("landed")
    # Spec 04 section 12 skips G2b/G2d only; change/test evidence remains required.
    packet["run_status"] = "completed"
    report = packet["report"]
    inputs = report["inputs"]
    contents = json.dumps({"status": "complete", "criteria": json.loads((root / inputs["claims"]["file"]).read_bytes())["criteria"],
                           "items": [{"id": "1", "state": "done", "live": False}]}).encode()
    (root / inputs["claims"]["file"]).write_bytes(contents)
    inputs["claims"]["sha256"] = hashlib.sha256(contents).hexdigest()
    output_file = root / report["artifact"]["file"]
    output_file.write_text(render_report(json.loads(contents)))
    report["artifact"]["sha256"] = hashlib.sha256(output_file.read_bytes()).hexdigest()
    report["claims_check"] = receipt("claims", run_status="completed", contradictions=[],
                                     input_sha256={key: ref["sha256"] for key, ref in inputs.items()})
    persist()
    assert inspect_ticket_validation(335)["state"] == "ready_for_qa"


def test_real_enforcement_receipts_drive_qa_before_owner_acceptance(evidence, repository):
    root, packet, persist, receipt = evidence
    checkout, base, fixed, _ = repository
    packet.update(base_commit=base, head_commit=fixed)
    packet["contract"]["visual"] = False
    packet["checker"]["commit"] = fixed
    quote = root / packet["source"]["quote"]["file"]
    transcript = root / packet["source"]["transcript"]["file"]
    literals = root / "literals.txt"
    literals.write_text("Fix the widget.\n")
    # Spec 04 G2b, line 59: the same reproduction must fail on base and pass on fix.
    command = [sys.executable, "-B", "-c", "from example import VALUE; print(VALUE); assert VALUE"]
    for option, commit in (("before", base), ("after", fixed)):
        artifact = packet["proof"][option + "_reproduction"]
        artifact["commit"] = commit
        probe = subprocess.run(["git", "-C", str(checkout), "show", f"{commit}:example.py"],
                               check=True, capture_output=True)
        assert probe.stdout == (b"VALUE = False\n" if option == "before" else b"VALUE = True\n")
        reproduction = root / f"{option}-checkout"
        reproduction.mkdir()
        (reproduction / "example.py").write_bytes(probe.stdout)
        probe = subprocess.run(command, cwd=reproduction, capture_output=True)
        assert probe.returncode == (1 if option == "before" else 0), probe.stderr
        artifact["result"] = "fail" if probe.returncode else "pass"
        (root / artifact["output"]["file"]).write_bytes(probe.stdout)
        artifact["output"]["sha256"] = hashlib.sha256(probe.stdout).hexdigest()
        artifact["command"] = shlex.join(command)
    cases = (
        (1, (checkout, fixed), packet["landed"], "ancestry"),
        (2, (literals, quote, "--transcript", transcript), packet["contract"], "literal_check"),
        (3, (checkout, base, fixed, "--test-cmd", f"{sys.executable} -m pytest -p no:cacheprovider -q {{tests}}",
             "--named-test", "test_example.py::test_fix"), packet["proof"], "revert_check"),
    )
    for number, args, owner, key in cases:
        result = run_script(number, args, 0)
        owner[key] = receipt(**result)
    server_root = root / "http"
    server_root.mkdir()
    (server_root / "version").write_text(json.dumps({"commit": fixed}))
    with ThreadingHTTPServer(("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=server_root)) as server:
        worker = Thread(target=server.serve_forever)
        worker.start()
        try:
            read = run_script(4, (checkout, "dev", "--url", f"http://127.0.0.1:{server.server_port}/version"), 0)
        finally:
            server.shutdown()
            worker.join(timeout=5)
    landed = packet["landed"]
    landed["environment_reads"]["dev"] = receipt(**read)
    report = packet["report"]
    inputs = report["inputs"]
    inputs.update(ancestry=landed["ancestry"], deploy=landed["environment_reads"]["dev"])
    # Spec 04 G1/G2b/G4: bind the criterion to the actual fix-commit check above.
    candidate = packet["proof"]["after_reproduction"]
    packet["contract"]["criteria"]["1"]["command"] = candidate["command"]
    claims_file = root / inputs["claims"]["file"]
    report_claims = json.loads(claims_file.read_bytes())
    report_claims["criteria"]["1"] = receipt(
        "criterion", criterion_id="1", head_commit=fixed, command=candidate["command"],
        exit_code=probe.returncode, output=candidate["output"],
    )
    claims_file.write_text(json.dumps(report_claims))
    inputs["claims"]["sha256"] = hashlib.sha256(claims_file.read_bytes()).hexdigest()
    claims = run_script(5, tuple(root / inputs[key]["file"] for key in ("claims", "ancestry", "deploy", "run")), 0)
    report["claims_check"] = receipt(**claims)
    persist()
    require_validation_lane(335, "QA", previous_lane="In Progress")
    with pytest.raises(ValidationBlocked):
        require_validation_lane(335, "Complete", previous_lane="QA")
    (root / inputs["claims"]["file"]).write_text('{"status":"INCOMPLETE"}')
    with pytest.raises(ValidationBlocked):
        require_validation_lane(335, "QA", previous_lane="In Progress")


def test_board_rejects_unproved_close_and_records_override_once(evidence, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from distr.core.db import Chat, get_session
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
    from distr.gui.web.routes import dev_approvals
    from distr.gui.web.routes import kanban as kanban_routes
    from distr.gui.web.routes.kanban import create_routes

    # Other route tests can import this module before the isolated DB fixture.
    monkeypatch.setattr(kanban_routes, "get_session", get_session)

    fixture_dir, packet, persist, receipt = evidence
    with get_session() as db:
        board = KanbanBoard(name="Validation fixture")
        root = Chat(title="Validation fixture")
        db.add_all([board, root])
        db.flush()
        lanes = [KanbanLane(board_id=board.id, name=name, position=index)
                 for index, name in enumerate(("Backlog", "In Progress", "QA", "Complete"))]
        db.add_all(lanes)
        db.flush()
        ticket = KanbanTicket(lane_id=lanes[1].id, title="Validation fixture", position=0, source_chat_id=root.id)
        db.add(ticket)
        db.flush()
        turn = Chat(parent_id=root.id, input=f"Accept ticket #{ticket.id} with G3 failed")
        db.add(turn)
        db.flush()
        ticket_id, board_id, turn_id, qa_id, complete_id = ticket.id, board.id, turn.id, lanes[2].id, lanes[3].id
    packet.update(ticket_id=ticket_id, board_id=board_id)
    runtime = json.loads((fixture_dir / packet["launch"]["runtime"]["file"]).read_bytes())
    runtime["ticket_id"] = ticket_id
    runtime["sessions"][0].update(ticket_id=ticket_id, board_id=board_id)
    packet["launch"]["runtime"] = receipt("runtime", **runtime)
    packet["landed"]["ancestry"] = receipt("ancestry", result="fail", fix_commit=FIX, main_head=MAIN, is_ancestor=False)
    persist()
    if ticket_id != 335:
        fixture_dir.rename(fixture_dir.with_name(str(ticket_id)))

    monkeypatch.setattr(dev_approvals, "_require_token", lambda request: None)
    app = FastAPI()
    app.include_router(create_routes(), prefix="/api")
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        base = f"/api/tickets/tickets/{ticket_id}"
        click = {"origin": "http://127.0.0.1:8765", "sec-fetch-site": "same-origin",
                 "sec-fetch-mode": "cors", dev_approvals.USER_ACTION_HEADER: "click", "X-Decisions-Actor": "user"}
        assert client.put(base + "/move", json={"lane_id": qa_id, "position": 0}).status_code == 409
        assert client.put(base + "/move", json={"lane_id": complete_id, "position": 0}, headers=click).status_code == 409
        assert client.post(base + "/validation/accept", json={"turn_id": turn_id, "gate": "G3"}).status_code == 403
        for _ in range(2):
            response = client.post(base + "/validation/accept", json={"turn_id": turn_id, "gate": "G3"}, headers=click)
            assert response.status_code == 200, response.text
            assert response.json()["label"] == "Complete, accepted with G3 failed"
        validation = client.get(base + "/validation").json()["validation"]
        assert validation["gates"]["G3"] == "fail"
        assert "acceptance" not in validation
        history = client.get(base + "/lane-history").json()["entries"]
        complete_moves = [row for row in history if row["to_lane"] == "Complete"]
        assert len(complete_moves) == 1
        assert complete_moves[0]["reason"] == "Complete, accepted with G3 failed"
