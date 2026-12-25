"""Surface-neutral Actionability Gate: conversation vs work."""

from __future__ import annotations

from distr.core.workflow.actionability import classify_actionability


def test_conversation_question_status_and_thanks_do_not_become_work():
    for text, kind in [
        ("Thanks, that looks great.", "remark"),
        ("ok cool", "remark"),
        ("What's the status of the report?", "status"),
        ("Where are we on the checkout fix?", "status"),
        ("What if we moved the button to the sidebar?", "question"),
        ("Why is the header blue?", "question"),
        ("Do not do anything yet.", "conversation"),
        ("never mind, forget it", "conversation"),
    ]:
        decision = classify_actionability(text, surface="telegram")
        assert decision["actionable"] is False, (text, decision)
        assert decision["kind"] == kind, (text, decision)


def test_clear_work_requests_are_actionable_on_every_surface():
    for text in [
        "Fix the footer alignment.",
        "Can you update the checkout page?",
        "Please create a ticket for the report bug.",
        "also fix the footer spacing",
        "I need you to refactor the report query.",
        "Let's tighten the header spacing.",
        "Run the regression tests and investigate the failure.",
        "resume the interrupted work",
    ]:
        for surface in ("telegram", "desktop", "remote", "voice"):
            decision = classify_actionability(text, surface=surface, project_id=9)
            assert decision["actionable"] is True, (text, surface, decision)
            assert decision["kind"] == "work_execute"
            assert decision["surface"] == surface and decision["project_scope"] is True


def test_vague_work_asks_for_clarification_instead_of_creating_a_work_item():
    for text in ["fix it", "make it better", "do something"]:
        decision = classify_actionability(text)
        assert decision["actionable"] is False
        assert decision["kind"] == "work_candidate"
        assert decision["needs_clarification"] is True
        assert "What specifically" in decision["reply"]


def test_orchestrator_handoff_does_not_queue_conversation(monkeypatch):
    from distr.core.workflow import oracle_thread_handoff as handoff
    from distr.core.workflow.development_threads import ensure_development_thread

    tid = int(ensure_development_thread(title="Gate thread", project_id=None, source_type="orchestrator"))
    monkeypatch.setattr(
        "distr.core.workflow.development_control.is_duplicate_instruction",
        lambda *a, **k: False,
    )
    monkeypatch.setattr(
        "distr.core.workflow.development_control.enqueue_command",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("conversation must not enqueue work")),
    )

    result = handoff.send_instruction_to_thread(tid, "Thanks, that looks great.")

    assert result["queued"] is False and result["started"] is False
    assert result["status"] == "remark"
    assert "No work item created" in result["message"]


def test_orchestrator_handoff_asks_clarification_for_vague_work(monkeypatch):
    from distr.core.workflow import oracle_thread_handoff as handoff
    from distr.core.workflow.development_threads import ensure_development_thread

    tid = int(ensure_development_thread(title="Gate clarify", project_id=None, source_type="orchestrator"))
    monkeypatch.setattr("distr.core.chat_approvals.current_approval_surface", lambda: "telegram")
    sent: list[str] = []
    monkeypatch.setattr(
        "distr.core.initiative.outcome_flow.send_telegram",
        lambda text, **kwargs: sent.append(text) or True,
    )
    monkeypatch.setattr(
        "distr.core.workflow.development_control.enqueue_command",
        lambda *a, **k: (_ for _ in ()).throw(AssertionError("vague work must not enqueue")),
    )

    result = handoff.send_instruction_to_thread(tid, "fix it")

    assert result["status"] == "clarification_needed" and result["queued"] is False
    assert "What specifically" in result["message"]
    assert sent and "What specifically" in sent[-1]


def test_work_intake_uses_the_same_actionability_gate():
    from distr.core.work_intake import WorkIntake, WorkIntakeAction
    from distr.core.work_intake.service import OrchestratorIntakeService

    service = OrchestratorIntakeService()
    for text in ("Thanks, that looks great.", "What's the status of the report?"):
        decision = service.classify(WorkIntake(source="telegram", user_text=text))
        assert decision.action == WorkIntakeAction.ANSWER_DIRECTLY, (text, decision)

    vague = service.classify(WorkIntake(source="telegram", user_text="fix it", metadata={"project_id": 9}))
    assert vague.action == WorkIntakeAction.ASK_MISSING_INFO
    assert "What specifically" in (vague.response_text or "")

    work = service.classify(WorkIntake(source="telegram", user_text="Can you fix the checkout error?"))
    assert work.action in {WorkIntakeAction.CREATE_TICKET, WorkIntakeAction.RUN_WORKFLOW}
