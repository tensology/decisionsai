"""Tests for startup project deactivation, >=90% mention detection, and open-ended write-ups."""

from __future__ import annotations

import contextlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from distr.core.db import Base, Chat
from distr.core.db.kanban import KanbanBoard, KanbanLane
from distr.core.db.projects import Project
from distr.core.kanban.scope import clear_active_scope
from distr.core.project_routing import (
    detect_high_confidence_project_mention,
    detect_project_activation_candidate,
)
from distr.core.work_intake import WorkIntake, WorkIntakeAction
from distr.core.work_intake.service import OrchestratorIntakeService


def _factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)


@contextlib.contextmanager
def _session_ctx(factory):
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def _seed_projects(factory):
    with _session_ctx(factory) as db:
        projects = [
            Project(
                id=1,
                name="BidDemo",
                folder_location="/tmp/biddemo",
                additional_trigger_words='["auction now","biddemo"]',
                in_use=False,
            ),
            Project(
                id=2,
                name="Storefront",
                folder_location="/tmp/storefront",
                additional_trigger_words='["store front","storefront"]',
                in_use=False,
            ),
            Project(
                id=6,
                name="ThatShirtShow",
                folder_location="/tmp/thatshirtshow",
                additional_trigger_words='["that shirt show"]',
                in_use=False,
            ),
            Project(
                id=8,
                name="Northwind",
                folder_location="/tmp/northwind",
                additional_trigger_words='["northwind"]',
                in_use=False,
            ),
            Project(
                id=9,
                name="DecisionsAI",
                folder_location="/tmp/decisionsai",
                additional_trigger_words='["decisions"]',
                in_use=True,
            ),
            Project(
                id=12,
                name="Booking Portal",
                folder_location="/tmp/pmc",
                additional_trigger_words="[]",
                in_use=False,
            ),
            Project(
                id=18,
                name="Trading",
                folder_location="/tmp/trading",
                additional_trigger_words="[]",
                in_use=False,
            ),
            Project(
                id=21,
                name="MailShot",
                folder_location="/tmp/mailshot",
                additional_trigger_words="[]",
                in_use=False,
            ),
        ]
        db.add_all(projects)
        db.flush()
        boards = []
        for pos, p in enumerate(projects):
            b = KanbanBoard(
                id=100 + p.id,
                name=p.name,
                default_project_id=p.id,
                in_use=(p.id == 9),
                archived=False,
                position=pos,
            )
            db.add(b)
            db.flush()
            db.add(KanbanLane(board_id=b.id, name="Backlog", position=0))
            p.kanban_board_id = b.id
            boards.append(b)
        db.add(Chat(id=2565, title="Main Telegram", input="hello", project_id=None))


def test_clear_active_scope_and_deactivate_all_projects(monkeypatch):
    from distr.core.agent.services.rag import project as rag_project

    factory = _factory()
    _seed_projects(factory)
    monkeypatch.setattr("distr.core.db.get_session", lambda: _session_ctx(factory))
    rag_project._active_project_id = 9
    rag_project._project_rag_services[9] = object()

    with _session_ctx(factory) as db:
        cleared_p, cleared_b = clear_active_scope(db)
        assert cleared_p == 1
        assert cleared_b == 1

    # Re-activate one project and test deactivate_all_projects()
    with _session_ctx(factory) as db:
        db.get(Project, 2).in_use = True
        db.get(KanbanBoard, 102).in_use = True
    rag_project._active_project_id = 2
    rag_project._project_rag_services[2] = object()

    res = rag_project.deactivate_all_projects()
    assert res["success"] is True
    assert res["projects_deactivated"] == 1
    assert res["boards_deactivated"] == 1
    assert rag_project._active_project_id is None
    assert rag_project._project_rag_services == {}

    with _session_ctx(factory) as db:
        assert db.query(Project).filter(Project.in_use == True).count() == 0  # noqa: E712
        assert db.query(KanbanBoard).filter(KanbanBoard.in_use == True).count() == 0  # noqa: E712


def test_unified_server_startup_deactivates_all_projects_out_of_the_box(monkeypatch):
    from distr.core.agent.services.rag import project as rag_project
    from distr.gui.web import server as web_server

    factory = _factory()
    _seed_projects(factory)
    monkeypatch.setattr("distr.core.db.get_session", lambda: _session_ctx(factory))
    monkeypatch.setattr(web_server, "create_app", lambda: SimpleNamespace(state=SimpleNamespace()))
    monkeypatch.setattr(
        web_server.uvicorn,
        "Server",
        lambda _cfg: SimpleNamespace(run=lambda: None),
    )
    monkeypatch.setattr(web_server.uvicorn, "Config", lambda *a, **k: SimpleNamespace())

    srv = web_server.UnifiedGuiServer(host="127.0.0.1", port=8799)
    srv._run_server_thread()

    with _session_ctx(factory) as db:
        assert db.query(Project).filter(Project.in_use == True).count() == 0  # noqa: E712
        assert db.query(KanbanBoard).filter(KanbanBoard.in_use == True).count() == 0  # noqa: E712
    assert rag_project._active_project_id is None


@pytest.mark.parametrize(
    "text",
    [
        "Give me a breakdown of moringa, astaxanthin, and NAD.",
        "Write up a breakdown of vitamins and telomeres.",
        "You probably have credit now.",
        "I have some hard decisions to make about supplements.",
        "What do you think about stock trading tips?",
        "Let's look at charter flights next month.",
        "Where did I put that blue shirt?",
        "Check my Gmail or MailShot inbox for Siobhan.",
        "Write a vitamin breakdown, it's not for a project.",
        "Deactivate the project and write up a summary of zinc.",
    ],
)
def test_non_project_and_weak_phrases_do_not_match_projects(text):
    factory = _factory()
    _seed_projects(factory)
    with _session_ctx(factory) as db:
        assert detect_high_confidence_project_mention(db, text, min_confidence=0.90) is None


@pytest.mark.parametrize(
    ("text", "expected_name"),
    [
        ("Can you check Storefront?", "Storefront"),
        ("Look at the Northwind logs.", "Northwind"),
        ("Open DecisionsAI settings.", "DecisionsAI"),
        ("Let's work on Booking Portal.", "Booking Portal"),
        ("Check Storefront checkout.", "Storefront"),
    ],
)
def test_high_confidence_project_mentions_match_without_mutating_db(text, expected_name, monkeypatch):
    factory = _factory()
    _seed_projects(factory)
    # Clear active project DecisionsAI first so DecisionsAI is also eligible for suggestion.
    with _session_ctx(factory) as db:
        clear_active_scope(db)
    monkeypatch.setattr("distr.core.db.get_session", lambda: _session_ctx(factory))

    cand = detect_project_activation_candidate(text, chat_id=2565, min_confidence=0.90)
    assert cand is not None
    assert cand["project_name"] == expected_name
    assert cand["confidence"] >= 0.90

    # Verify DB state was NOT mutated (no silent activation).
    with _session_ctx(factory) as db:
        assert db.query(Project).filter(Project.in_use == True).count() == 0  # noqa: E712


def test_already_active_project_returns_no_activation_candidate(monkeypatch):
    factory = _factory()
    _seed_projects(factory)  # DecisionsAI (id=9) is in_use=True
    monkeypatch.setattr("distr.core.db.get_session", lambda: _session_ctx(factory))

    assert (
        detect_project_activation_candidate(
            "Let's check DecisionsAI.", chat_id=2565, min_confidence=0.90
        )
        is None
    )


def test_core_mixin_tracks_pending_project_suggestion_without_auto_activating(monkeypatch):
    from distr.core import chat as chat_mod
    from distr.core.agent.services.llm import core_mixin

    factory = _factory()
    _seed_projects(factory)
    with _session_ctx(factory) as db:
        clear_active_scope(db)
    monkeypatch.setattr("distr.core.db.get_session", lambda: _session_ctx(factory))

    cls = next(
        v
        for v in vars(core_mixin).values()
        if isinstance(v, type) and hasattr(v, "_ensure_user_message_persisted")
    )
    llm = cls.__new__(cls)
    llm._messages = []
    llm._is_telegram_request = False
    llm.chat_manager = SimpleNamespace(
        get_current_chat=lambda: 2565,
        add_user_message=lambda cid, t, source_platform=None: 999,
    )
    llm._notify_transcription_progress = lambda *a, **k: None

    with patch.object(chat_mod.ChatService, "get_chat_history", return_value=[]), \
         patch("distr.core.chat_manager.bind_active_chat_turn"), \
         patch("distr.core.agent.services.llm.core_mixin.signal_manager"):
        llm._ensure_user_message_persisted("Can you check Storefront for me?")
        assert llm._pending_project_activation_suggestion is not None
        assert llm._pending_project_activation_suggestion["project_name"] == "Storefront"
        with _session_ctx(factory) as db:
            assert db.get(Project, 2).in_use is False

        # Subsequent open-ended turn clears the suggestion.
        llm._ensure_user_message_persisted("Write me a breakdown of vitamin C.")
        assert llm._pending_project_activation_suggestion is None


def test_context_prompt_invalidates_cache_on_deactivation_and_injects_ask_note(monkeypatch):
    from distr.core.agent.services.llm.mixins.context_prompt import ContextPromptMixin

    class _Host(ContextPromptMixin):
        def __init__(self):
            self._agent_name = "Hayley"
            self._username = "the owner"
            self._model_name = "deepseek/deepseek-v4.1-flash"
            self._persona = "You are Hayley."
            self._tools = {}
            self._default_template_raw = "Agent {agent_name} {username} {tools_description} {dropped_files_context}"
            self._messages = []
            self._get_dropped_files_context = lambda chat_id=None: ""
            self._get_provider_name = lambda: "openrouter"

    active_state = {"proj": {"id": 9, "name": "DecisionsAI"}, "ctx": "## ACTIVE PROJECT: DecisionsAI"}
    monkeypatch.setattr(
        "distr.core.agent.services.rag.project.get_active_project",
        lambda: active_state["proj"],
    )
    monkeypatch.setattr(
        "distr.core.agent.services.rag.project.get_active_project_context",
        lambda: active_state["ctx"],
    )
    monkeypatch.setattr(
        "distr.core.developer_context.build_developer_context",
        lambda chat_id=None: SimpleNamespace(to_sectioned_prompt_text=lambda max_chars=6000: ""),
    )
    monkeypatch.setattr(
        "distr.core.desktop_awareness.get_desktop_inject_block",
        lambda mark_injected=True: "",
    )
    monkeypatch.setattr(
        "distr.core.agent.memory_capture.remembered_entries",
        lambda: [],
    )

    host = _Host()
    host._pending_project_activation_suggestion = None
    msg1 = host._build_system_message(chat_id=2565, include_tools_description=False)["content"]
    assert "ACTIVE PROJECT: DecisionsAI" in msg1

    # Even if dev context didn't mutate another string, active_project_id change busts _cached_template.
    active_state["proj"] = None
    active_state["ctx"] = None
    msg2 = host._build_system_message(chat_id=2565, include_tools_description=False)["content"]
    assert "ACTIVE PROJECT" not in msg2
    assert "Would you like to activate" not in msg2

    host._pending_project_activation_suggestion = {
        "project_id": 2,
        "project_name": "Storefront",
        "confidence": 1.0,
        "matched_term": "Storefront",
    }
    msg3 = host._build_system_message(chat_id=2565, include_tools_description=False)["content"]
    assert "Would you like to activate Storefront?" in msg3


@pytest.mark.parametrize(
    "text",
    [
        "Give me a breakdown of moringa powered effects on telomeres and yamanaka factors",
        "Write up a breakdown of vitamins",
        "Do a write up on astaxanthin and NAD",
        "Just write the paragraph",
        "Go ahead and write it up",
        "Respond in text about Pelargonium sidoides",
        "Make a list of supplements",
        "Create a summary of vitamin C",
        "Analyse moringa",
        "It's not for a project, write up the breakdown",
        "Deactivate the project",
    ],
)
def test_open_ended_writeups_never_trigger_which_project_in_telegram(monkeypatch, text):
    factory = _factory()
    _seed_projects(factory)
    with _session_ctx(factory) as db:
        clear_active_scope(db)
    monkeypatch.setattr("distr.core.work_intake.service.get_session", lambda: _session_ctx(factory))
    monkeypatch.setattr("distr.core.orchestrator.emit_channel_intake_event", lambda **k: None)

    svc = OrchestratorIntakeService()
    intake = WorkIntake(source="telegram", user_text=text, source_user_id="984897897", source_thread_id="984897897")
    classified = svc.classify(intake)
    assert classified.action == WorkIntakeAction.ANSWER_DIRECTLY, f"{text!r} -> {classified.action.value}"

    decision = svc.ingest(intake)
    assert decision.action == WorkIntakeAction.ANSWER_DIRECTLY
    assert decision.handled is False
    assert "which project" not in (decision.response_text or "").lower()
