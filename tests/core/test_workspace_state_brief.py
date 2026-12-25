"""Tests for typed workspace state, evidence gate, and bounded brief compiler."""

from __future__ import annotations

import json

import pytest

import distr.core.workspace_memory.paths as wm_paths
from distr.core.workspace_memory.brief import (
    DEFAULT_CHAR_BUDGET,
    compile_brief,
    refresh_pickup_brief,
)
from distr.core.workspace_memory.paths import HANDOFF_FILE, STATE_FILE, companion_memory_file, companion_root
from distr.core.workspace_memory.pickup_handoff import build_pickup_brief, write_handoff
from distr.core.workspace_memory.state import (
    add_decision,
    add_invariant,
    add_note,
    apply_memory_delta,
    bootstrap_state_from_legacy,
    compact_state,
    ensure_state_file,
    evidence_gate,
    is_claim_verified,
    load_state,
    record_evidence,
    save_state,
    state_digest,
    upsert_open_work,
)


@pytest.fixture(autouse=True)
def _workspace_root(tmp_path, monkeypatch):
    monkeypatch.setattr(wm_paths, "WORKSPACES_ROOT", tmp_path / "workspaces")
    monkeypatch.setattr("distr.core.mempalace.wiring.dual_write_workspace_event", lambda **_: None)
    monkeypatch.setattr("distr.core.workspace_memory.sync.sync_projection_for_project", lambda *a, **kw: {})
    return tmp_path / "workspaces"


def test_state_round_trip_and_idempotent_ids():
    entry = add_decision("projects", 9, text="Threads are stateless jobs over project state.")
    again = add_decision("projects", 9, text="Threads are stateless jobs over project state.")
    assert entry["id"] == again["id"]
    state = load_state("projects", 9)
    assert len(state["decisions"]) == 1
    assert state["decisions"][0]["text"].startswith("Threads are stateless")


def test_decision_supersede_replaces_old_and_keeps_new():
    old = add_decision("projects", 9, text="Use SQLite for memory.")
    new = add_decision("projects", 9, text="Use JSON state files for memory.", supersedes=old["id"])
    state = load_state("projects", 9)
    texts = [d["text"] for d in state["decisions"]]
    assert "Use SQLite for memory." not in texts
    assert "Use JSON state files for memory." in texts
    assert new["supersedes"] == old["id"]


def test_invariant_dedupe_and_compaction_caps_lists():
    add_invariant("projects", 9, rule="Never expose another project's rows.", source="regression 2026-10-30")
    add_invariant("projects", 9, rule="Never expose another project's rows.")
    assert len(load_state("projects", 9)["invariants"]) == 1

    state = load_state("projects", 9)
    for i in range(150):
        state["evidence"].append(
            {"id": f"e-{i}", "claim": f"claim {i}", "command": "pytest", "result": "passed", "commit": "", "artifacts": [], "verified_at": ""}
        )
    compact_state(state)
    assert len(state["evidence"]) == 100
    assert state["evidence"][0]["claim"] == "claim 50"
    assert state["evidence"][-1]["claim"] == "claim 149"


def test_evidence_gate_requires_passed_evidence():
    state = load_state("projects", 9)
    assert not is_claim_verified(state, "tests pass")
    record_evidence("projects", 9, claim="tests pass", command="pytest -q tests/core", result="failed")
    gate = evidence_gate(load_state("projects", 9), ["tests pass"])
    assert gate["ok"] is False and gate["missing"] == ["tests pass"]
    record_evidence("projects", 9, claim="tests pass", command="pytest -q tests/core", result="passed", commit="abc1234")
    state = load_state("projects", 9)
    gate = evidence_gate(state, ["tests pass"])
    assert gate["ok"] is True and gate["satisfied"] == ["tests pass"]
    assert is_claim_verified(state, "Tests Pass ")


def test_corrupt_state_file_tolerated_and_scaffold_creates_state():
    path = companion_memory_file("projects", 12, STATE_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    state = load_state("projects", 12)
    assert state["decisions"] == [] and state["entity_id"] == "12"

    ensure_state_file("projects", 13)
    assert companion_memory_file("projects", 13, STATE_FILE).is_file()


def test_compile_brief_orders_sections_and_respects_budget():
    add_invariant("projects", 9, rule="QA to Complete is always a human action.")
    upsert_open_work("projects", 9, title="Brief compiler slice", ticket_id=304, next_action="wire tests")
    add_decision("projects", 9, text="State lives in state.json.", rationale="bounded memory")
    record_evidence("projects", 9, claim="47 backend checks pass", command="pytest -q", result="passed", commit="abc1234")
    add_note("projects", 9, "risks", "Hosted writes remain unverified.")
    add_note("projects", 9, "blockers", "Remote Desktop pair not reachable.")

    brief = compile_brief(entity_type="projects", entity_id=9, title="Memory slice")
    assert brief.text.startswith("# Pick up brief")
    assert "## Focus: Memory slice" in brief.text
    assert brief.included == [
        "Invariants",
        "Open work",
        "Decisions",
        "Evidence",
        "Risks",
        "Blockers",
    ]
    assert brief.truncated == []
    assert brief.char_count == len(brief.text)
    assert brief.char_count <= DEFAULT_CHAR_BUDGET
    # Priority order: invariants appear before decisions.
    assert brief.text.index("QA to Complete") < brief.text.index("State lives in state.json")


def test_compile_brief_is_bounded_when_handoff_and_state_are_huge():
    handoff = companion_memory_file("projects", 9, HANDOFF_FILE)
    handoff.parent.mkdir(parents=True, exist_ok=True)
    handoff.write_text(
        "# Handoff\n\n" + "OLDEST-MARKER\n" + ("filler line\n" * 2000) + "NEWEST-MARKER\n",
        encoding="utf-8",
    )
    for i in range(20):
        add_invariant("projects", 9, rule=f"invariant {i} " + "x" * 200)
        add_decision("projects", 9, text=f"decision {i} " + "y" * 200)

    brief = compile_brief(entity_type="projects", entity_id=9, char_budget=1800)
    assert brief.char_count <= 1800
    assert brief.truncated
    assert "NEWEST-MARKER" in brief.text or "Recent session" in brief.truncated
    assert "OLDEST-MARKER" not in brief.text


def test_compile_brief_digest_changes_only_with_content():
    first = compile_brief(entity_type="projects", entity_id=9)
    second = compile_brief(entity_type="projects", entity_id=9)
    assert first.digest == second.digest

    add_decision("projects", 9, text="New durable decision.")
    third = compile_brief(entity_type="projects", entity_id=9)
    assert third.digest != first.digest


def test_brief_keeps_handoff_compatibility_for_pickup_callers():
    write_handoff("tickets", 99, body="Pinterest world VR walkthrough parked.", source="test")
    pickup = build_pickup_brief(entity_type="tickets", entity_id=99, title="Ticket 99")
    assert pickup.startswith("# Pick up brief")
    assert "Pinterest world" in pickup
    assert "Read-only pickup" in pickup


def test_refresh_pickup_brief_writes_pickup_file():
    add_invariant("projects", 9, rule="Invariant survives refresh.")
    brief = refresh_pickup_brief(entity_type="projects", entity_id=9)
    path = companion_memory_file("projects", 9, "pickup.md")
    assert path.is_file()
    assert path.read_text(encoding="utf-8").strip() == brief.text
    assert "Invariant survives refresh." in brief.text


def test_bootstrap_state_from_legacy_imports_user_steers_idempotently():
    root = companion_root("projects", 9)
    (root / "memory").mkdir(parents=True, exist_ok=True)
    ledger = root / "memory" / "ledger.jsonl"
    ledger.write_text(
        "\n".join(
            json.dumps(entry)
            for entry in [
                {"ts": "2026-07-19T11:51:46Z", "event_type": "user_steer", "message": "Enforce human-only QA to Complete."},
                {"ts": "2026-07-19T12:00:00Z", "event_type": "codex_completed", "message": "IDE response completed."},
                {"ts": "2026-07-22T10:55:43Z", "event_type": "user_steer", "message": "Remove project-specific hardcoding."},
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    first = bootstrap_state_from_legacy("projects", 9)
    assert first["imported"] == 2
    second = bootstrap_state_from_legacy("projects", 9)
    assert second["imported"] == 0
    state = load_state("projects", 9)
    texts = {d["text"] for d in state["decisions"]}
    assert texts == {"Enforce human-only QA to Complete.", "Remove project-specific hardcoding."}
    assert state_digest(state)


def test_save_state_preserves_schema_and_recomputes_updated_at():
    state = load_state("projects", 9)
    state["decisions"].append({"text": "raw decision without id"})
    save_state("projects", 9, state)
    saved = json.loads(companion_memory_file("projects", 9, STATE_FILE).read_text(encoding="utf-8"))
    assert saved["schema"] == 1
    assert saved["decisions"][0]["id"].startswith("d-")
    assert saved["updated_at"].endswith("Z")


def test_apply_memory_delta_maps_structured_fields_into_state():
    counts = apply_memory_delta(
        "projects",
        9,
        {
            "decisions": ["Keep the loop view default."],
            "constraints": ["QA to Complete is always a human action."],
            "evidence": ["47 backend checks passed"],
            "commands": ["pytest -q tests/core"],
            "risks": ["Hosted writes remain unverified."],
            "blockers": ["None"],
            "lessons": ["Re-read the ticket before editing."],
        },
        passed=True,
        source="workflow step 3",
    )
    assert counts == {"decisions": 1, "invariants": 1, "evidence": 1, "facts": 1, "risks": 1, "blockers": 0}
    state = load_state("projects", 9)
    assert state["decisions"][0]["text"] == "Keep the loop view default."
    assert state["invariants"][0]["rule"] == "QA to Complete is always a human action."
    assert state["evidence"][0]["command"] == "pytest -q tests/core"
    assert is_claim_verified(state, "47 backend checks passed")
    assert state["risks"] == ["Hosted writes remain unverified."]
    assert state["facts"] == ["Re-read the ticket before editing."]

    apply_memory_delta(
        "projects", 9, {"evidence": ["unverified claim"]}, passed=False, source="workflow step 4"
    )
    state = load_state("projects", 9)
    assert not is_claim_verified(state, "unverified claim")


def test_feedback_steer_and_correction_update_typed_state():
    from distr.core.workspace_memory.feedback_sync import persist_worker_feedback

    persist_worker_feedback(
        message="Never duplicate status badges on the kanban row UI.",
        event_type="manual_fix",
        source="cursor",
        ticket_id=42,
        project_id=7,
        skip_human_intervention=True,
    )
    project_state = load_state("projects", 7)
    assert any("status badges" in d["text"] for d in project_state["decisions"])
    assert any("status badges" in i["rule"] for i in project_state["invariants"])
    ticket_state = load_state("tickets", 42)
    assert any("status badges" in i["rule"] for i in ticket_state["invariants"])


def test_feedback_terminal_report_records_evidence_and_blockers():
    from distr.core.workspace_memory.feedback_sync import persist_worker_feedback

    report = (
        "Status: completed\n"
        "Summary: Fixed the brief compiler.\n"
        "Tests run: pytest -q tests/core/test_workspace_state_brief.py - 12 passed\n"
        "Blockers: none\n"
    )
    result = persist_worker_feedback(
        output=report,
        event_type="cli_completed",
        source="pi",
        ticket_id=42,
        project_id=7,
        skip_steering_log=True,
    )
    assert result.get("typed_state") is True
    state = load_state("projects", 7)
    assert state["evidence"], "terminal report should record evidence"
    assert any(e["result"] == "passed" for e in state["evidence"])
    gate = evidence_gate(state, [e["claim"] for e in state["evidence"]])
    assert gate["ok"] is True
    assert state["blockers"] == []

    persist_worker_feedback(
        output='Status: failed\nTests run: pytest -q - 2 failed\nBlockers: Remote pair unreachable\n',
        event_type="cli_failed",
        source="pi",
        ticket_id=42,
        project_id=7,
        skip_steering_log=True,
    )
    state = load_state("projects", 7)
    assert any(e["result"] == "failed" for e in state["evidence"])
    assert any("Remote pair" in b for b in state["blockers"])


def test_developer_context_injects_compiled_brief_without_pickup_keyword(monkeypatch):
    from distr.core.developer_context import (
        DeveloperBoardContext,
        DeveloperContextAssembler,
        DeveloperProjectContext,
    )
    from distr.core.workspace_memory.reader import WorkspaceContext

    captured: dict = {}

    def _fake_load(**kwargs):
        captured.update(kwargs)
        return WorkspaceContext(pickup_brief="# Pick up brief\n\n## Invariants\n\n- Never skip QA.")

    monkeypatch.setattr("distr.core.workspace_memory.reader.load_workspace_context", _fake_load)
    assembler = DeveloperContextAssembler()
    workspace = assembler._fetch_workspace(
        DeveloperProjectContext(id=9, name="DecisionsAI"),
        DeveloperBoardContext(id=1, name="Main"),
        [],
        [],
        "do the work",
    )
    assert captured["include_pickup_brief"] is True
    assert captured["pickup_char_budget"] == 2000
    assert "Never skip QA" in workspace["pickup_brief"]


def test_workflow_step_delta_writes_typed_state(monkeypatch, _workspace_root):
    import contextlib

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    import distr.core.db.kanban  # noqa: F401
    import distr.core.db.projects  # noqa: F401
    import distr.core.db.workflow  # noqa: F401
    from distr.core.db import Base
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, AutoWorkflowStep
    from distr.core.workflow.post_execution import PostExecutionMixin

    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextlib.contextmanager
    def _session():
        session = factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    with _session() as db:
        wf = AutoWorkflow(name="Development", workflow_type="project_cli", status="active")
        db.add(wf)
        db.flush()
        step = AutoWorkflowStep(
            workflow_id=wf.id, name="Implement typed state", position=0, action_type="send_to_project_cli", status="running"
        )
        db.add(step)
        db.flush()
        run = AutoWorkflowRun(
            workflow_id=wf.id,
            status="running",
            current_step_id=step.id,
            ticket_id=304,
            board_id=18,
            run_data=json.dumps({"project_id": 9}),
        )
        db.add(run)
        db.flush()
        step_id, run_id = int(step.id), int(run.id)

    monkeypatch.setattr("distr.core.workflow.post_execution.get_session", _session)
    report = (
        "Status: completed\n"
        "Summary: Added typed state bridge.\n"
        "Tests run: pytest -q tests/core/test_workspace_state_brief.py - 30 passed\n"
        "Files changed: distr/core/workspace_memory/state.py\n"
    )
    PostExecutionMixin()._persist_compact_step_memory(
        step_id=step_id, run_id=run_id, result_text=report, passed=True
    )

    for entity_type, entity_id in (("projects", 9), ("tickets", 304), ("runs", run_id)):
        state = load_state(entity_type, entity_id)
        assert state["evidence"], f"{entity_type} state should carry evidence"
        entry = state["evidence"][-1]
        assert "30 passed" in entry["claim"]
        assert entry["result"] == "passed"
        assert evidence_gate(state, [entry["claim"]])["ok"] is True

    failed_report = "Status: failed\nSummary: Broke the build.\nTests run: pytest -q - 2 failed\n"
    PostExecutionMixin()._persist_compact_step_memory(
        step_id=step_id, run_id=run_id, result_text=failed_report, passed=False
    )
    state = load_state("projects", 9)
    failed = [e for e in state["evidence"] if "2 failed" in e["claim"]]
    assert failed and failed[-1]["result"] == "failed"
    assert evidence_gate(state, ["tests: pytest -q - 2 failed"])["ok"] is False


def test_closure_gate_blocks_unverified_claims_until_evidence_passes():
    import pytest as _pytest

    from distr.core.kanban.validation import ValidationBlocked, require_validation_lane
    from distr.core.workspace_memory.state import closure_gate

    upsert_open_work(
        "tickets",
        304,
        title="Brief compiler slice",
        ticket_id=304,
        claims=["47 backend tests pass"],
    )
    gate = closure_gate(304)
    assert gate["ok"] is False
    assert gate["missing"][0]["claim"] == "47 backend tests pass"

    with _pytest.raises(ValidationBlocked) as blocked:
        require_validation_lane(304, "QA")
    assert "Typed evidence gate" in str(blocked.value)
    assert "47 backend tests pass" in str(blocked.value)

    # A failed attempt must not satisfy the gate.
    record_evidence("tickets", 304, claim="47 backend tests pass", command="pytest -q", result="failed")
    assert closure_gate(304)["ok"] is False

    record_evidence("tickets", 304, claim="47 backend tests pass", command="pytest -q", result="passed")
    assert closure_gate(304)["ok"] is True
    assert closure_gate(304)["satisfied"][0]["claim"] == "47 backend tests pass"

    # Gate now passes; the pre-existing canonical packet requirement still applies.
    with _pytest.raises(ValidationBlocked) as downstream:
        require_validation_lane(304, "QA")
    assert "Typed evidence gate" not in str(downstream.value)


def test_closure_gate_checks_ticket_linked_project_claims_only():
    from distr.core.workspace_memory.state import closure_gate

    upsert_open_work("projects", 9, title="Ticket 304 smoke", ticket_id=304, claims=["deploy smoke passes"])
    upsert_open_work("projects", 9, title="Ticket 305 smoke", ticket_id=305, claims=["other ticket claim"])
    upsert_open_work("projects", 9, title="Project-wide note", claims=["project-wide claim"])

    gate = closure_gate(304, project_id=9)
    assert gate["ok"] is False
    missing_claims = {m["claim"] for m in gate["missing"]}
    assert missing_claims == {"deploy smoke passes"}

    record_evidence("projects", 9, claim="deploy smoke passes", command="smoke", result="passed")
    assert closure_gate(304, project_id=9)["ok"] is True
    # Other ticket's claim still blocks that other ticket only.
    assert closure_gate(305, project_id=9)["ok"] is False


def test_closure_gate_ignores_closed_work_items():
    from distr.core.workspace_memory.state import closure_gate

    upsert_open_work(
        "tickets",
        400,
        title="Finished work",
        ticket_id=400,
        status="done",
        claims=["historical claim"],
    )
    assert closure_gate(400)["ok"] is True


def test_brief_renders_open_work_evidence_claims():
    upsert_open_work(
        "tickets",
        304,
        title="Brief compiler slice",
        ticket_id=304,
        claims=["47 backend tests pass"],
    )
    brief = compile_brief(entity_type="tickets", entity_id=304)
    assert "evidence: 47 backend tests pass" in brief.text
