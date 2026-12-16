"""Guards against project auto-activation hijacking personal/mail chats or matching stopwords."""

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.db import Base, Chat
from distr.core.db.kanban import KanbanBoard
from distr.core.db.projects import Project
from distr.core.project_routing import auto_activate_project_from_message, infer_ticket_project


def _make_db(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'routing.db'}")
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)

    def _session():
        return SessionLocal()

    return _session


def test_mail_service_lookup_does_not_auto_activate_mailshot_project(tmp_path, monkeypatch):
    get_session = _make_db(tmp_path)
    monkeypatch.setattr("distr.core.db.get_session", get_session)

    with get_session() as db:
        dec = Project(id=9, name="DecisionsAI", folder_location=str(tmp_path / "dec"), in_use=True)
        ms = Project(id=21, name="MailShot", folder_location=str(tmp_path / "ms"), in_use=False)
        db.add_all([dec, ms])
        db.flush()
        b1 = KanbanBoard(id=13, name="DecisionsAI", source="database", default_project_id=dec.id, in_use=True)
        b2 = KanbanBoard(id=22, name="MailShot", source="database", default_project_id=ms.id, in_use=False)
        db.add_all([b1, b2])
        db.flush()
        dec.kanban_board_id = b1.id
        ms.kanban_board_id = b2.id
        chat = Chat(id=2565, title="Personal", input="hello", project_id=None)
        db.add(chat)
        db.commit()

    # Personal email/Gmail/Mailshot query must NOT switch active project to MailShot.
    assert (
        auto_activate_project_from_message(
            "Do you know anything about Siobhan? Check my Gmail or Mail Shot.",
            chat_id=2565,
        )
        is None
    )
    with get_session() as db:
        assert db.get(Project, 9).in_use is True
        assert db.get(Project, 21).in_use is False

    # Explicit development/project work targeting MailShot still activates it.
    switched = auto_activate_project_from_message(
        "Create a ticket in the MailShot project for search filtering",
        chat_id=2565,
    )
    assert switched and switched["switched"] is True and switched["project_id"] == 21


def test_stopword_overlap_does_not_match_thatshirtshow_and_charter_still_matches(tmp_path):
    get_session = _make_db(tmp_path)
    with get_session() as db:
        db.add_all([
            Project(id=6, name="ThatShirtShow", additional_trigger_words='["that shirt show"]'),
            Project(id=9, name="DecisionsAI", in_use=True),
            Project(id=10, name="Plan My Charter", additional_trigger_words='["PMC"]'),
        ])
        db.commit()

        res = infer_ticket_project(
            db,
            "Well, it was actually the end of last year that it happened",
        )
        assert res["project_id"] == 9
        assert res["low_confidence"] is True
        assert res["reason"] == "current"

        charter = infer_ticket_project(db, "charter blueprint")
        assert charter["project_id"] == 10
        assert charter["reason"] == "keywords"
