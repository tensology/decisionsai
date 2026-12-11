from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from unittest.mock import patch


def test_ide_bridge_creates_project_chat_and_appends_prompt_and_response(tmp_path):
    import distr.core.db.projects  # noqa: F401
    from distr.core.chat import ChatService
    from distr.core.db import get_session
    from distr.core.db.kanban import ProjectExecutionEvent, ProjectExecutionSession
    from distr.core.db.projects import Project
    from distr.core.ide_bridge import ensure_ide_session, get_ide_progress, record_ide_event
    from distr.core.kanban.project_execution import create_execution_session

    project_dir = tmp_path / "demo"
    nested_dir = project_dir / "src"
    nested_dir.mkdir(parents=True)

    with get_session() as session:
        project = Project(name="Demo IDE", folder_location=str(project_dir), coding_backend="codex")
        session.add(project)
        session.commit()
        project_id = project.id
        ide_session_ids = [
            row.id
            for row in session.query(ProjectExecutionSession.id)
            .filter(ProjectExecutionSession.route_type == "ide_bridge")
            .all()
        ]
        if ide_session_ids:
            session.query(ProjectExecutionEvent).filter(
                ProjectExecutionEvent.session_id.in_(ide_session_ids),
            ).delete(synchronize_session=False)
            session.query(ProjectExecutionSession).filter(
                ProjectExecutionSession.id.in_(ide_session_ids),
            ).delete(synchronize_session=False)
        session.commit()

    with patch("distr.core.ide_bridge._latest_open_session", return_value=None), \
         patch("distr.core.ide_bridge.create_execution_session", create_execution_session):
        created = ensure_ide_session(
            source="codex",
            cwd=str(nested_dir),
            project_id=project_id,
        )
    chat_id = created["chat_id"]
    session_id = created["session"]["id"]
    session_project_id = created["session"].get("project_id") or project_id
    assert created["session"]["route_type"] == "ide_bridge"
    assert created["session"]["route_backend"] == "codex"

    prompt_result = record_ide_event(
        source="codex",
        cwd="",
        project_id=session_project_id,
        session_id=session_id,
        event_type="codex_prompt_submitted",
        status="observed",
        input_text="Please refactor the dashboard.",
    )
    assert prompt_result["chat_id"] == chat_id
    assert prompt_result["session"]["status"] == "running"
    assert prompt_result["session"]["events"][-1]["status"] == "observed"

    with pytest.raises(ValueError, match="Another mutating execution"):
        ensure_ide_session(
            source="codex",
            cwd=str(nested_dir),
            project_id=session_project_id,
            external_thread_id="other-codex-chat",
            allow_chat_creation=False,
        )

    complete_result = record_ide_event(
        source="codex",
        cwd="",
        project_id=session_project_id,
        session_id=session_id,
        event_type="codex_completed",
        output_text="Status: completed\nSummary: Dashboard refactored.",
    )
    assert complete_result["session"]["status"] == "completed"

    history = ChatService.get_chat_history(chat_id)
    assert {"role": "user", "content": "[Codex IDE] Please refactor the dashboard."} in history
    assert {
        "role": "assistant",
        "content": "[Codex IDE] Status: completed\nSummary: Dashboard refactored.",
    } in history

    progress = get_ide_progress(session_id=session_id)
    assert progress["session"]["id"] == session_id
    assert progress["session"]["status"] == "completed"
    assert [event["event_type"] for event in progress["session"]["events"]][-2:] == [
        "codex_prompt_submitted",
        "codex_completed",
    ]


def test_ide_bridge_returns_404_when_folder_is_not_a_project(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from distr.gui.web.routes.ide_bridge import create_routes

    app = FastAPI()
    app.include_router(create_routes(), prefix="/api")
    client = TestClient(app)

    resp = client.post(
        "/api/ide/sessions",
        json={"source": "codex", "cwd": str(tmp_path / "unknown")},
    )

    assert resp.status_code == 404
    assert resp.json()["success"] is False


def test_ide_bridge_rejects_session_id_from_other_project_or_source(tmp_path):
    import distr.core.db.projects  # noqa: F401
    from distr.core.db import get_session
    from distr.core.db.projects import Project
    from distr.gui.web.routes.ide_bridge import create_routes

    cursor_dir = tmp_path / "cursor-project"
    codex_dir = tmp_path / "codex-project"
    cursor_dir.mkdir()
    codex_dir.mkdir()

    with get_session() as session:
        cursor_project = Project(name="Cursor Project", folder_location=str(cursor_dir), coding_backend="cursor")
        codex_project = Project(name="Codex Project", folder_location=str(codex_dir), coding_backend="codex")
        session.add(cursor_project)
        session.add(codex_project)
        session.commit()

    app = FastAPI()
    app.include_router(create_routes(), prefix="/api")
    client = TestClient(app)

    created = client.post(
        "/api/ide/sessions",
        json={"source": "cursor", "cwd": str(cursor_dir)},
    ).json()
    session_id = created["session"]["id"]

    wrong_project = client.post(
        "/api/ide/sessions/event",
        json={
            "source": "cursor",
            "cwd": str(codex_dir),
            "session_id": session_id,
            "event_type": "cursor_prompt_submitted",
            "input": "Wrong project should not attach.",
        },
    )
    assert wrong_project.status_code == 404
    assert "does not match" in wrong_project.json()["error"]

    wrong_source = client.post(
        "/api/ide/sessions/event",
        json={
            "source": "codex",
            "cwd": str(cursor_dir),
            "session_id": session_id,
            "event_type": "codex_prompt_submitted",
            "input": "Wrong source should not attach.",
        },
    )
    assert wrong_source.status_code == 404
    assert "does not match" in wrong_source.json()["error"]


def test_plugin_thread_id_stays_on_the_same_session_after_completion(tmp_path):
    import distr.core.db.projects  # noqa: F401
    from distr.core.db.projects import Project
    from distr.core.db import get_session
    from distr.core.ide_bridge import record_ide_event

    project_dir = tmp_path / "tensorg"
    project_dir.mkdir()
    with get_session() as session:
        project = Project(name="TensorG", folder_location=str(project_dir), coding_backend="cursor")
        session.add(project)
        session.commit()
        project_id = project.id

    first = record_ide_event(
        source="cursor",
        cwd=str(project_dir),
        project_id=project_id,
        event_type="cursor_completed",
        output_text="Hello World",
        payload={"thread_id": "cursor-chat-a", "external_thread_id": "cursor-chat-a"},
    )
    second = record_ide_event(
        source="cursor",
        cwd=str(project_dir),
        project_id=project_id,
        event_type="cursor_prompt_submitted",
        input_text="Also add a test",
        payload={"thread_id": "cursor-chat-a", "external_thread_id": "cursor-chat-a"},
    )
    assert first["session"]["id"] == second["session"]["id"]
    record_ide_event(
        source="cursor",
        cwd=str(project_dir),
        project_id=project_id,
        event_type="cursor_completed",
        output_text="The first chat finished its work.",
        payload={"external_thread_id": "cursor-chat-a"},
    )
    other = record_ide_event(
        source="cursor",
        cwd=str(project_dir),
        project_id=project_id,
        event_type="cursor_prompt_submitted",
        input_text="Different chat",
        payload={"thread_id": "cursor-chat-b", "external_thread_id": "cursor-chat-b"},
    )
    assert other["session"]["id"] != first["session"]["id"]

    with pytest.raises(ValueError, match="Another mutating execution"):
        record_ide_event(
            source="cursor",
            cwd=str(project_dir),
            project_id=project_id,
            event_type="cursor_prompt_submitted",
            input_text="Resume the first chat.",
            payload={"external_thread_id": "cursor-chat-a"},
        )
    with get_session() as session:
        from distr.core.db.kanban import ProjectExecutionSession

        assert session.get(ProjectExecutionSession, first["session"]["id"]).status == "completed"

    record_ide_event(
        source="cursor",
        cwd=str(project_dir),
        project_id=project_id,
        event_type="cursor_completed",
        output_text="The second chat finished its work.",
        payload={"external_thread_id": "cursor-chat-b"},
    )
    resumed = record_ide_event(
        source="cursor",
        cwd=str(project_dir),
        project_id=project_id,
        event_type="cursor_prompt_submitted",
        input_text="Resume the first chat.",
        payload={"external_thread_id": "cursor-chat-a"},
    )
    assert resumed["session"]["id"] == first["session"]["id"]


@pytest.mark.parametrize("external_thread_id", [None, "saved-codex-chat"])
def test_conversation_origin_ide_event_respects_chat_scope(tmp_path, external_thread_id):
    import distr.core.db.projects  # noqa: F401
    from distr.core.chat import ChatService
    from distr.core.db import Chat, get_session
    from distr.core.db.projects import Project
    from distr.core.ide_bridge import record_ide_event

    project_dir = tmp_path / "demo"
    project_dir.mkdir()

    with get_session() as session:
        project = Project(name="Demo IDE", folder_location=str(project_dir), coding_backend="codex")
        session.add(project)
        session.commit()
        project_id = project.id

    chat_id, _ = ChatService.create_new_chat(title="Current working chat")
    with get_session() as session:
        root_count_before = session.query(Chat).filter(Chat.parent_id.is_(None)).count()

    result = record_ide_event(
        source="codex",
        cwd=str(project_dir),
        project_id=project_id,
        event_type="codex_prompt_submitted",
        input_text="Let's discuss what needs doing before dispatch.",
        payload={"external_thread_id": external_thread_id} if external_thread_id else None,
        allow_chat_creation=False,
    )

    expected_chat_id = None if external_thread_id else chat_id
    assert result["chat_id"] == expected_chat_id
    expected_message = {
        "role": "user",
        "content": "[Codex IDE] Let's discuss what needs doing before dispatch.",
    }
    assert (expected_message in ChatService.get_chat_history(chat_id)) is (external_thread_id is None)
    assert result["session"]["events"][-1]["event_type"] == "codex_prompt_submitted"
    with get_session() as session:
        root_count_after = session.query(Chat).filter(Chat.parent_id.is_(None)).count()
    assert root_count_after == root_count_before
