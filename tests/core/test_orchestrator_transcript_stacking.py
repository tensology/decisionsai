"""Tests for startup greeting persistence and stacked pre-tool spoken messages."""

from __future__ import annotations

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core import chat_manager as cm_module
from distr.core import chat_turns as ct_module
from distr.core.db import Base, Chat, Settings


def _make_session(monkeypatch):
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        db.add(Settings())
        db.commit()
    monkeypatch.setattr(cm_module, "get_session", Session)
    monkeypatch.setattr(ct_module, "get_session", Session)
    return Session


def test_standalone_startup_greeting_persists_without_overwriting_user_turn(monkeypatch):
    Session = _make_session(monkeypatch)
    with Session() as db:
        root = Chat(title="Hayley Williams", provider="openrouter", model_name="deepseek")
        db.add(root)
        db.flush()
        user_turn = Chat(parent_id=root.id, input="Pending user question", response=None)
        db.add(user_turn)
        db.commit()
        root_id = int(root.id)
        turn_id = int(user_turn.id)

    manager = cm_module.ChatManagerCore()
    greeting = "Morning Paul, ready when you are."
    row_id = manager.add_assistant_message(root_id, greeting, is_final=False, as_standalone=True)
    assert row_id is not None and row_id != turn_id

    with Session() as db:
        orig = db.get(Chat, turn_id)
        greet_row = db.get(Chat, row_id)
        assert orig.response is None
        assert greet_row.parent_id == root_id
        assert greet_row.input is None
        assert greet_row.response == greeting


def test_record_pre_tool_message_persists_and_deduplicates(monkeypatch):
    Session = _make_session(monkeypatch)
    with Session() as db:
        root = Chat(title="Hayley Williams", provider="openrouter", model_name="deepseek")
        db.add(root)
        db.flush()
        turn = Chat(parent_id=root.id, input="What did I do today?", response=None)
        db.add(turn)
        db.commit()
        root_id = int(root.id)
        turn_id = int(turn.id)

    first = ct_module.record_pre_tool_message(
        root_id,
        "Let me actually go pull the threads rather than guess.",
        turn_id=turn_id,
    )
    second = ct_module.record_pre_tool_message(
        root_id,
        "Let me actually go pull the threads rather than guess.",
        turn_id=turn_id,
    )
    assert first is not None
    assert first["event_type"] == "pre_tool_message"
    assert first["summary"] == "Let me actually go pull the threads rather than guess."
    assert second["event_id"] == first["event_id"]
