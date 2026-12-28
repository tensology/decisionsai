"""Local dry-run: WA classify → TG yes/no/add → fold → readiness → ticket create."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest
from sqlalchemy import create_engine, text

from distr.core.kanban import whatsapp_intake_approval as wi
from distr.core.work_intake import WorkIntake, WorkIntakeAction, OrchestratorIntakeService


def _iso(monkeypatch, tmp_path):
    from distr.core.db.kanban import KanbanTicket

    monkeypatch.setenv("DECISIONS_DB_DIR", str(tmp_path))
    engine = create_engine(f"sqlite:///{tmp_path / 'wa_intake.db'}")
    monkeypatch.setattr(wi, "engine", engine)
    wi.ensure_tables()
    KanbanTicket.__table__.create(engine)
    return engine


def test_readiness_phrases_and_markup():
    labels = [b["text"] for b in wi.intake_markup("tok")["inline_keyboard"][0]]
    assert labels == ["Yes", "No", "Add"]
    assert "ready" in wi.READINESS_PHRASES
    assert "build it" in wi.READINESS_PHRASES
    assert "create ticket" in wi.READINESS_PHRASES


def test_approval_prompt_asks_to_snapshot_and_run_as_a_thread():
    from distr.core.comms import find_robotic_leaks

    prompt = wi.format_approval_prompt(
        draft_text="Checkout fails on mobile",
        classified_action="create_ticket",
        classified_reason="work",
    )
    assert "Checkout fails on mobile" in prompt
    assert "Classified as" not in prompt
    assert "Folded adds:" not in prompt
    assert "execute it end to end" not in prompt.lower()
    assert "compact this batch into one ticket" not in prompt.lower()
    assert "**Yes**" in prompt and "**No**" in prompt and "**Add**" in prompt
    assert find_robotic_leaks(prompt) == []


def test_repeat_approval_reports_retained_ticket_after_merge(monkeypatch, tmp_path):
    engine = _iso(monkeypatch, tmp_path)
    monkeypatch.setattr(wi, "_linked_scope_error", lambda _payload: "")
    monkeypatch.setattr(wi, "_mark_batch_snapshot", Mock())
    decision = SimpleNamespace(ticket_id=42, workflow_run_id=None, status="ticket_created",
                               diagnostics={"development_chat_id": 820})
    ingest = Mock(return_value=decision)
    monkeypatch.setattr("distr.core.work_intake.get_work_intake_service", lambda: SimpleNamespace(ingest=ingest))
    pending = wi.stage_whatsapp_intake(
        intake_payload={"source": "whatsapp", "user_text": "Check the existing packing record"},
        classified_action="run_workflow", draft_text="Check the existing packing record",
    )
    callback = f"wi:{pending['token']}:yes"
    initial = wi.handle_telegram_reply(callback, chat_id=11)
    assert initial["action"] == "ready" and initial["workflow_run_id"] is None

    with engine.begin() as conn:
        conn.execute(text("""
            INSERT INTO kanban_tickets (id, lane_id, title, merged_into_ticket_id, source_chat_id)
            VALUES (42, 1, 'Original', 43, 820), (43, 1, 'Next', 44, 821),
                   (44, 1, 'Retained', NULL, 822)
        """))
    repeated = wi.handle_telegram_reply(callback, chat_id=11)
    assert repeated["ticket_id"] == 44 and repeated["development_chat_id"] == 822
    assert "ticket #44" in repeated["text"] and repeated["idempotent"] is True
    assert wi._row(pending["token"])["ticket_id"] == 42
    assert "Execution is awaiting confirmation" in initial["text"]
    assert "time tracking starts" not in initial["text"]
    ingest.assert_called_once()


def test_linked_whatsapp_approval_reuses_a_trimmed_batch(monkeypatch, tmp_path):
    _iso(monkeypatch, tmp_path)

    def stage(ids, *, board_id=7, transcript=None):
        return wi.stage_whatsapp_intake(
            intake_payload={
                "source": "whatsapp",
                "source_thread_id": "example@g.us",
                "requested_outcome": "Run the linked batch",
                "metadata": {
                    "linked_intake_authorized": True,
                    "linked_board_id": board_id,
                    "linked_project_id": 9,
                    "message_ids": ids,
                },
            },
            classified_action="run_workflow",
            draft_text=transcript or "\n".join(f"Client: message {value}" for value in ids),
            source_fingerprint="whatsapp:" + ",".join(map(str, ids)),
        )

    original = stage([44, 46, 47, 49])
    trimmed = stage([46, 47, 49])
    assert trimmed["deduplicated"] is True
    assert trimmed["token"] == original["token"]
    assert trimmed["draft_text"] == original["draft_text"]

    assert stage([46, 47, 49, 50])["deduplicated"] is False
    assert stage([47, 49], board_id=8)["deduplicated"] is False
    assert stage([46, 49])["deduplicated"] is False
    assert stage([49], transcript="Client: changed message")["deduplicated"] is False


@pytest.mark.parametrize(("first_is_trimmed", "added_note"), [(False, ""), (True, ""), (False, "Extra context")])
def test_overlapping_issued_whatsapp_cards_can_only_start_one_run(monkeypatch, tmp_path, first_is_trimmed, added_note):
    _iso(monkeypatch, tmp_path)
    monkeypatch.setattr(wi, "_linked_scope_error", lambda payload: "")
    monkeypatch.setattr(wi, "_mark_batch_snapshot", Mock())

    def stage(ids):
        return wi.stage_whatsapp_intake(
            intake_payload={
                "source": "whatsapp",
                "source_thread_id": "example@g.us",
                "requested_outcome": "Run the linked batch",
                "metadata": {
                    "linked_intake_authorized": True,
                    "linked_board_id": 7,
                    "linked_project_id": 9,
                    "message_ids": ids,
                },
            },
            classified_action="run_workflow",
            draft_text="\n".join(f"Client: message {value}" for value in ids),
            source_fingerprint="whatsapp:" + ",".join(map(str, ids)),
        )["token"]

    trimmed, full = stage([46, 49]), stage([44, 46, 49])
    first, second = (trimmed, full) if first_is_trimmed else (full, trimmed)
    assert first != second
    if added_note:
        wi._fold_add(second, added_note, chat_id=11)
    interleaved_result = []

    def ingest(intake, *, execute):
        if not interleaved_result:
            interleaved_result.append(None)
            interleaved_result[0] = wi.handle_telegram_reply(f"wi:{second}:yes", chat_id=11)
        return SimpleNamespace(
            ticket_id=42, workflow_run_id=62, status="workflow_started",
            diagnostics={"development_chat_id": 82},
        )

    run = Mock(side_effect=ingest)
    monkeypatch.setattr("distr.core.work_intake.get_work_intake_service", lambda: SimpleNamespace(ingest=run))
    result = wi.handle_telegram_reply(f"wi:{first}:yes", chat_id=11)
    replay = wi.handle_telegram_reply(f"wi:{second}:yes", chat_id=11)
    assert result["action"] == "ready"
    assert interleaved_result[0]["action"] == "ready_failed"
    assert replay["ticket_id"] == 42
    assert run.call_count == 1
    if first_is_trimmed or added_note:
        assert "earlier context" in replay["text"]
        assert wi._row(second)["status"] == "pending"
        if added_note:
            assert json.loads(wi._row(second)["added_instructions"]) == [added_note]
    else:
        assert replay["action"] == "already_handled"
        assert wi._row(second)["status"] == "superseded"


def test_approval_at_capacity_keeps_ticket_without_claiming_a_run(monkeypatch, tmp_path):
    from distr.core.initiative import outcome_flow

    _iso(monkeypatch, tmp_path)
    monkeypatch.setattr(wi, "_linked_scope_error", lambda payload: "")
    monkeypatch.setattr(wi, "_mark_batch_snapshot", Mock())
    staged = wi.stage_whatsapp_intake(
        intake_payload={"source": "whatsapp", "user_text": "Run the fixture"},
        classified_action="run_workflow",
        draft_text="Run the fixture",
    )
    token = staged["token"]
    run = Mock(return_value=SimpleNamespace(
        ticket_id=42, workflow_run_id=None, status="execution_blocked",
        diagnostics={"reason_code": "ticket_capacity", "development_chat_id": 82},
    ))
    monkeypatch.setattr("distr.core.work_intake.get_work_intake_service", lambda: SimpleNamespace(ingest=run))
    result = wi.handle_telegram_reply(f"wi:{token}:yes", chat_id=11)
    assert result["ticket_id"] == 42 and result["workflow_run_id"] is None
    assert "Three tickets are active" in result["text"]
    assert wi._row(token)["error"] == "ticket_capacity"
    save_flow = Mock()
    monkeypatch.setattr(outcome_flow, "save_flow", save_flow)
    reply = outcome_flow.humanize_intake_result(result)
    assert "Three tickets are active" in reply["text"]
    assert "started it" not in reply["text"]
    assert save_flow.call_args.kwargs["status"] == "blocked"
    assert wi.handle_telegram_reply(f"wi:{token}:yes", chat_id=11)["ticket_id"] == 42
    run.assert_called_once()


def test_automatic_intake_reports_a_capacity_hold(monkeypatch):
    from distr.core.initiative import outcome_flow

    paused = {"action": "ready", "reason_code": "ticket_capacity", "ticket_id": 42,
              "development_chat_id": 82, "text": "Three tickets are active. Ticket #42 is saved."}
    monkeypatch.setattr(wi, "_execute_ready", Mock(return_value=paused))
    monkeypatch.setattr(outcome_flow, "announce_own_start", Mock())
    monkeypatch.setattr(outcome_flow, "audit", Mock())
    save_flow = Mock()
    notify_owner = Mock()
    monkeypatch.setattr(outcome_flow, "save_flow", save_flow)
    monkeypatch.setattr(outcome_flow, "notify_owner", notify_owner)
    ctx = {"client": "Fixture client", "source": "whatsapp", "source_label": "WhatsApp"}

    assert outcome_flow._own_accept("fixture-token", ctx, {}) == paused

    assert save_flow.call_args.kwargs["status"] == "blocked"
    assert save_flow.call_args.kwargs["run_id"] is None
    notify_owner.assert_called_once_with(paused["text"], {}, kind="own_blocked",
                                        source="whatsapp", client="Fixture client")


def test_wa_classify_stages_tg_yes_no_add_then_ready_creates_ticket(monkeypatch, tmp_path):
    """Furthest local dry-run without live Alex Telegram presses."""
    engine = _iso(monkeypatch, tmp_path)
    monkeypatch.setenv("DECISIONSAI_WHATSAPP_INTAKE_APPROVAL", "1")
    monkeypatch.setenv("DECISIONSAI_WHATSAPP_DRY_RUN", "1")

    sent = []

    class FakeManager:
        def send_to_telegram(self, message, reply_markup=None, interaction_token=None):
            sent.append({"text": message, "reply_markup": reply_markup})
            return True

    monkeypatch.setattr(
        "distr.core.kanban.ticket_workflow_engagement._telegram_manager_from_app",
        lambda: FakeManager(),
    )
    # The intake card now respects "Telegram conversations" (2026-11-11), so the
    # dry-run turns it on explicitly in Standard posture.
    import distr.core.utils as core_utils

    _real_settings = core_utils.load_settings_from_db
    monkeypatch.setattr(
        core_utils,
        "load_settings_from_db",
        lambda *a, **k: {**(_real_settings(*a, **k) or {}), "initiative_allow_telegram": True,
                         "initiative_level": "operate"},
    )

    # Avoid durable board/ticket DB — prove gate + fold + readiness handoff.
    created = {}

    def fake_create(self, intake, decision):
        decision.ticket_id = 4242
        decision.board_id = 7
        decision.project_id = 3
        decision.workflow_id = 11
        decision.handled = True
        decision.status = "ticket_created"
        decision.response_text = "Created ticket #4242"
        created["intake_text"] = intake.text
        created["meta"] = dict(intake.metadata or {})

    def fake_start(self, intake, decision):
        decision.workflow_run_id = 555
        decision.status = "workflow_started"
        decision.diagnostics["development_chat_id"] = 909
        decision.response_text = "Created ticket #4242 and started workflow run #555."
        created["started"] = True

    monkeypatch.setattr(OrchestratorIntakeService, "_create_ticket", fake_create)
    monkeypatch.setattr(OrchestratorIntakeService, "_start_workflow", fake_start)
    monkeypatch.setattr(OrchestratorIntakeService, "_start_lightweight_execution", Mock())
    monkeypatch.setattr(
        OrchestratorIntakeService,
        "_log_decision",
        staticmethod(lambda *a, **k: None),
    )

    # Fresh decision each classify() — return_value would mutate across stage→ready.
    from distr.core.work_intake.contracts import WorkIntakeDecision

    def _classify(_self, _intake):
        return WorkIntakeDecision(
            WorkIntakeAction.CREATE_TICKET,
            "test",
            diagnostics={"execute_lightweight": True},
        )

    # Reset singleton so readiness ingest uses patched class methods.
    import distr.core.work_intake.service as intake_service

    intake_service._service = None

    # 1) WA message → classify → stage (no ticket yet)
    intake = WorkIntake(
        source="whatsapp",
        user_text="Create a ticket: fix the checkout button on mobile",
        source_message_id="wa-dry-1",
        source_thread_id="120363@g.us",
        source_user_id="Client",
        metadata={"jid": "120363@g.us", "jid_phone": "120363", "message_ids": [1]},
    )
    with patch.object(OrchestratorIntakeService, "classify", autospec=True, side_effect=_classify):
        monkeypatch.setattr(wi, "_linked_scope_error", lambda payload: "")
        decision = OrchestratorIntakeService().ingest(intake)

        assert decision.action == WorkIntakeAction.REQUEST_APPROVAL
        assert decision.status == "pending_approval"
        assert decision.ticket_id is None
        token = decision.diagnostics["whatsapp_intake_token"]
        assert token
        assert len(sent) == 1
        labels = [b["text"] for b in sent[0]["reply_markup"]["inline_keyboard"][0]]
        assert "Accept" in labels and "Decline" in labels
        assert sent[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"].endswith(":yes")
        # Standard-posture card is humanized (no IDs); it asks to take the work on.
        assert "take it on" in sent[0]["text"].lower()

        # 2) Add fold
        folded = wi.handle_telegram_reply(f"wi:{token}:add", chat_id=42)
        assert folded["action"] == "add_prompt"
        folded2 = wi.handle_telegram_reply("include the iOS Safari repro steps", chat_id=42)
        assert folded2["action"] == "add"
        assert "iOS Safari" in folded2["text"]

        # 3) Readiness → ticket + workflow start (Dev thread / time via start_workflow path)
        ready = wi.handle_telegram_reply("build it", chat_id=42)
        assert ready["action"] == "ready"
        assert ready["ticket_id"] == 4242
        assert ready["workflow_run_id"] == 555
        assert ready["development_chat_id"] == 909
        assert created.get("started") is True
        assert created["meta"].get("intake_approval_confirmed") is True
        assert "iOS Safari" in created["intake_text"]

        with engine.connect() as conn:
            status = conn.execute(
                text("SELECT status FROM whatsapp_intake_approvals WHERE token=:t"),
                {"t": token},
            ).scalar_one()
        assert status == "created"


def test_plain_add_prefix_and_no_discard(monkeypatch, tmp_path):
    engine = _iso(monkeypatch, tmp_path)
    pending = wi.stage_whatsapp_intake(
        intake_payload={"source": "whatsapp", "user_text": "Create a ticket: paint the bike shed"},
        classified_action="create_ticket",
        classified_reason="test",
        draft_text="Create a ticket: paint the bike shed",
    )
    token = pending["token"]
    # Bind chat by simulating notify path update via fold
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE whatsapp_intake_approvals SET telegram_chat_id='99' WHERE token=:t"),
            {"t": token},
        )
    folded = wi.handle_telegram_reply("add use matte black", chat_id=99)
    assert folded["action"] == "add"
    discarded = wi.handle_telegram_reply("no", chat_id=99)
    assert discarded["action"] == "no"
    with engine.connect() as conn:
        status = conn.execute(
            text("SELECT status FROM whatsapp_intake_approvals WHERE token=:t"),
            {"t": token},
        ).scalar_one()
    assert status == "discarded"


def test_add_context_prefix_and_voice_style_ready(monkeypatch, tmp_path):
    """Voice notes become plain text after STT; same readiness/add phrases apply."""
    engine = _iso(monkeypatch, tmp_path)
    pending = wi.stage_whatsapp_intake(
        intake_payload={"source": "whatsapp", "user_text": "Create a ticket: ship the menu"},
        classified_action="create_ticket",
        draft_text="Create a ticket: ship the menu",
    )
    token = pending["token"]
    with engine.begin() as conn:
        conn.execute(
            text("UPDATE whatsapp_intake_approvals SET telegram_chat_id='7' WHERE token=:t"),
            {"t": token},
        )
    folded = wi.handle_telegram_reply("add context: vegetarian options only", chat_id=7)
    assert folded["action"] == "add"
    assert "vegetarian" in folded["text"].lower()

    created = {}

    def fake_create(self, intake, decision):
        decision.ticket_id = 77
        decision.workflow_id = 1
        decision.handled = True
        decision.status = "ticket_created"
        created["text"] = intake.text

    def fake_start(self, intake, decision):
        decision.workflow_run_id = 88
        decision.diagnostics["development_chat_id"] = 99
        decision.status = "workflow_started"

    from distr.core.work_intake.contracts import WorkIntakeDecision
    import distr.core.work_intake.service as intake_service

    intake_service._service = None
    monkeypatch.setattr(OrchestratorIntakeService, "_create_ticket", fake_create)
    monkeypatch.setattr(OrchestratorIntakeService, "_start_workflow", fake_start)
    monkeypatch.setattr(OrchestratorIntakeService, "_start_lightweight_execution", Mock())
    monkeypatch.setattr(
        OrchestratorIntakeService,
        "_log_decision",
        staticmethod(lambda *a, **k: None),
    )

    def _classify(_self, _intake):
        return WorkIntakeDecision(
            WorkIntakeAction.CREATE_TICKET,
            "test",
            diagnostics={"execute_lightweight": True},
        )

    with patch.object(OrchestratorIntakeService, "classify", autospec=True, side_effect=_classify):
        monkeypatch.setattr(wi, "_linked_scope_error", lambda payload: "")
        # Simulated voice transcript saying readiness phrase
        ready = wi.handle_telegram_reply("ready", chat_id=7)
    assert ready["action"] == "ready"
    assert ready["ticket_id"] == 77
    assert "vegetarian" in created["text"].lower()


def test_unverified_whatsapp_approval_is_rejected_before_ticket_creation(monkeypatch, tmp_path):
    engine = _iso(monkeypatch, tmp_path)
    pending = wi.stage_whatsapp_intake(
        intake_payload={"source": "whatsapp", "user_text": "fix this"},
        classified_action="run_workflow",
        draft_text="fix this",
    )

    result = wi.handle_telegram_reply(f"wi:{pending['token']}:yes", chat_id=7)

    assert result["action"] == "scope_rejected"
    assert "did not create or execute anything" in result["text"]
    with engine.connect() as conn:
        status = conn.execute(
            text("SELECT status FROM whatsapp_intake_approvals WHERE token=:token"),
            {"token": pending["token"]},
        ).scalar_one()
    assert status == "rejected_scope"


def test_linked_email_batch_is_deduplicated_and_revalidated(monkeypatch, tmp_path):
    _iso(monkeypatch, tmp_path)
    link = SimpleNamespace(
        board_id=7,
        project_id=9,
        board_name="Client Delivery",
        project_name="Client Site",
    )
    monkeypatch.setattr(
        "distr.core.kanban.email_intake_rules.resolve_email_link",
        lambda sender: link,
    )
    payload = {
        "source": "email",
        "message_ids": ["m-1", "m-2"],
        "thread_ids": ["thread-1"],
        "messages": [
            {
                "id": "m-1",
                "thread_id": "thread-1",
                "from": "Client <client@example.com>",
                "subject": "Bug",
                "body": "Checkout fails",
                "source": "gmail",
            },
            {
                "id": "m-2",
                "thread_id": "thread-1",
                "from": "client@example.com",
                "subject": "More detail",
                "body": "It fails on mobile",
                "source": "gmail",
            },
        ],
        "sender_email": "client@example.com",
        "linked_board_id": 7,
        "linked_project_id": 9,
    }

    first = wi.stage_linked_email_batch(payload)
    second = wi.stage_linked_email_batch(payload)

    assert first["deduplicated"] is False
    assert second["deduplicated"] is True
    assert second["token"] == first["token"]
    assert wi._linked_scope_error(json.loads(wi._row(first["token"])["intake_json"])) == ""
