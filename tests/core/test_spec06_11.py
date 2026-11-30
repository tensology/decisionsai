import json
from contextlib import contextmanager

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core import chat_turns
from distr.core.db import Base, Chat
from distr.core.db.workflow import DevelopmentWorkItem
from distr.core.initiative import job_progress as jp


@pytest.mark.parametrize("development", [True, False])
def test_thread_direct_progress_records(tmp_path, monkeypatch, development):
    engine = create_engine(f"sqlite:///{tmp_path / 'turns.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine)

    @contextmanager
    def session():
        with factory() as db:
            yield db

    monkeypatch.setattr("distr.core.db.get_session", session)
    monkeypatch.setattr(chat_turns, "get_session", session)
    monkeypatch.setenv("DECISIONS_DB_DIR", str(tmp_path))
    monkeypatch.setenv("DECISIONS_JOB_PROGRESS_LOG", "1")
    monkeypatch.setattr(jp, "enabled", lambda: True)
    monkeypatch.setattr(jp, "_clean", lambda text, limit: str(text or "")[:limit])
    monkeypatch.setattr(jp, "_remote_active", lambda: True)
    monkeypatch.setattr(jp, "_remote_push", lambda payload: True)
    # Flush deterministically; no timers or real transport.
    monkeypatch.setattr(jp, "_schedule", jp.flush)
    jp.reset_for_tests()
    try:
        with session() as db:
            root = Chat(title="Sample Development work")
            db.add(root)
            db.flush()
            turn = Chat(parent_id=root.id, input="Check the sample process")
            db.add(turn)
            if development:
                db.add(DevelopmentWorkItem(chat_id=root.id, project_id=7, identity_key="sample-progress"))
            db.commit()
            chat_id, turn_id = root.id, turn.id
        for event, title in [("turn_started", "Request received"),
                             ("tool_completed", "Step one"), ("tool_completed", "Step two"),
                             ("turn_completed", "Complete")]:
            assert chat_turns.create_event(chat_id, event, turn_id=turn_id, title=title,
                status="completed" if event == "turn_completed" else "running", broadcast=False)
        path = tmp_path / "logs" / "job_progress.jsonl"
        if not development:
            assert not path.exists()
            return
        records = [json.loads(line) for line in path.read_text().splitlines()]
        assert [row["state"] for row in records] == ["running", "running", "running", "done"]
        assert len({row["run"] for row in records}) == 1
        job = jp.get_job(f"turn:{chat_id}:{turn_id}")
        assert [line.kind for line in job.lines] == ["picked_up", "step", "step", "done"]
        assert [line.text for line in job.lines[1:3]] == ["Step one", "Step two"]
    finally:
        jp.reset_for_tests()
        engine.dispose()
