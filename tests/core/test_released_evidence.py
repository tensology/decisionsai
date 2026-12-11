import json
from subprocess import check_output

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from distr.core.db import Base
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket, KanbanTicketLaneHistory
from distr.core.db.projects import Project
from distr.core.kanban.released_evidence import move_reviewed_release, record_verified_release
from distr.core.kanban.validation import ValidationBlocked, require_validation_lane


def test_release_review_is_scoped_and_can_advance_existing_work(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_EVIDENCE_DIR", str(tmp_path / "evidence"))
    monkeypatch.setenv("DECISIONSAI_INTERNAL_API_TOKEN", "local-fixture-token-not-for-deployment")

    def git(*args):
        return check_output(["git", "-C", str(tmp_path), *args]).decode().strip()

    git("init", "--initial-branch=main")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
        "commit", "--allow-empty", "-m", "Fixture release")
    revision = git("rev-parse", "HEAD")
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        project = Project(name="Fixture", folder_location=str(tmp_path))
        board = KanbanBoard(name="Fixture board")
        backlog = KanbanLane(name="Backlog", board=board)
        qa = KanbanLane(name="QA", board=board)
        complete = KanbanLane(name="Done", board=board)
        ticket = KanbanTicket(title="Released correction", lane=backlog, context_notes='{"check":"Passed"}')
        db.add_all((project, board, ticket))
        db.flush()
        ticket.linked_project_id = project.id
        scope = {"board_id": board.id, "project_id": project.id, "ticket": ticket}
        review = {"board_id": board.id, "revision": revision, "note_keys": ["check"],
                  "review": "Verified the deployed fixture and its test.", "owner_request": "Move verified work."}
        with pytest.raises(ValidationBlocked, match="canonical evidence"):
            require_validation_lane(ticket.id, "QA", **scope)
        with pytest.raises(ValueError, match="Git history"):
            record_verified_release(ticket, project, target="qa", **{**review, "revision": "0" * 40})
        record_verified_release(ticket, project, target="qa", **review)
        assert move_reviewed_release(db, ticket, target="qa") == qa.name
        with pytest.raises(ValidationBlocked):
            require_validation_lane(ticket.id, "Done", **scope)
        with pytest.raises(ValidationBlocked):
            require_validation_lane(ticket.id, "QA", **{**scope, "project_id": project.id + 1})
        record_verified_release(ticket, project, target="complete", **review)
        assert move_reviewed_release(db, ticket, target="complete") == complete.name
        assert db.query(KanbanTicketLaneHistory).count() == 2
        ticket.context_notes = json.dumps({"check": "Replaced evidence"})
        with pytest.raises(ValidationBlocked):
            require_validation_lane(ticket.id, "Done", **scope)
    engine.dispose()
