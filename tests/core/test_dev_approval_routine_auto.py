"""Routine auto-approval for Development file actions + Telegram answer buttons."""

from __future__ import annotations

import json
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from distr.core.db import Chat, get_session
from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket, KanbanTicketAuditEntry
from distr.core.db.projects import Project
from distr.core.db.workflow import DevelopmentWorkItem
from distr.gui.web.routes import dev_approvals as dev_approvals_route


def _client(monkeypatch):
    monkeypatch.setattr(dev_approvals_route, "_require_token", lambda request: None)
    notifications: list = []
    monkeypatch.setattr(dev_approvals_route, "_notify_dev_approval_request", lambda row: notifications.append(row))
    monkeypatch.setattr(dev_approvals_route, "_post_card", lambda row: "ev_test")
    app = FastAPI()
    app.include_router(dev_approvals_route.router)
    return TestClient(app), notifications


def _project_chat(tmp_path, *, project_name="Routine Project", mode="standard", autonomy=None):
    folder = tmp_path / project_name.replace(" ", "_")
    folder.mkdir(parents=True, exist_ok=True)
    with get_session() as db:
        project = Project(name=project_name, folder_location=str(folder))
        db.add(project)
        db.flush()
        chat = Chat(
            title="Routine thread",
            project_id=project.id,
            params=json.dumps({"development": {"permission_profile": {"mode": mode}}}),
        )
        if autonomy is not None:
            chat.autonomy_level = autonomy
        db.add(chat)
        db.commit()
        return int(project.id), str(folder), int(chat.id)


def _allow_project(monkeypatch, project_id: int):
    monkeypatch.setattr(
        "distr.core.workflow.dev_auto_approve._settings",
        lambda: {"dev_routine_auto_approve_projects": [project_id]},
    )


def _request(client, chat_id: int, *, action="overwrite", details=None, args_hash="hash_1"):
    response = client.post(
        "/api/dev-approvals/request",
        json={
            "tool": "files",
            "action": action,
            "args_hash": args_hash,
            "chat_id": chat_id,
            "summary": "overwrite existing file",
            "details": details or {},
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_routine_overwrite_inside_opted_in_project_is_auto_approved(tmp_path, monkeypatch):
    project_id, folder, chat_id = _project_chat(tmp_path)
    _allow_project(monkeypatch, project_id)
    client, notifications = _client(monkeypatch)
    target = f"{folder}/app.py"

    created = _request(client, chat_id, details={"path": target})
    assert created["status"] == "approved"
    assert created["details"]["_auto_approval"]["policy"] == "routine_files"
    assert notifications == []

    got = client.get(f"/api/dev-approvals/{created['request_id']}").json()
    assert got["status"] == "approved"
    approval_id = got.get("approval_id")
    assert approval_id
    consumed = client.post(
        "/api/dev-approvals/consume",
        json={
            "approval_id": approval_id,
            "tool": "files",
            "action": "overwrite",
            "args_hash": "hash_1",
            "chat_id": chat_id,
            "turn_id": None,
        },
    )
    assert consumed.json()["ok"] is True


def test_move_inside_project_is_auto_approved_only_when_both_paths_are_inside(tmp_path, monkeypatch):
    project_id, folder, chat_id = _project_chat(tmp_path)
    _allow_project(monkeypatch, project_id)
    client, _ = _client(monkeypatch)

    ok = _request(
        client,
        chat_id,
        action="move",
        details={"from": f"{folder}/a.py", "to": f"{folder}/sub/a.py"},
        args_hash="move_in",
    )
    assert ok["status"] == "approved"

    outside = _request(
        client,
        chat_id,
        action="move",
        details={"from": f"{folder}/a.py", "to": f"{tmp_path}/escaped/a.py"},
        args_hash="move_out",
    )
    assert outside["status"] == "pending"


def test_non_routine_actions_and_outside_targets_keep_asking(tmp_path, monkeypatch):
    project_id, folder, chat_id = _project_chat(tmp_path)
    _allow_project(monkeypatch, project_id)
    client, notifications = _client(monkeypatch)

    trash = _request(client, chat_id, action="trash", details={"path": f"{folder}/a.py"}, args_hash="trash")
    assert trash["status"] == "pending"

    protected = _request(client, chat_id, details={"path": f"{folder}/.git/config"}, args_hash="git")
    assert protected["status"] == "pending"

    calendar = client.post(
        "/api/dev-approvals/request",
        json={
            "tool": "calendar",
            "action": "delete",
            "args_hash": "cal",
            "chat_id": chat_id,
            "summary": "delete event",
            "details": {"event_id": "1"},
        },
    ).json()
    assert calendar["status"] == "pending"
    assert len(notifications) == 3


def test_project_must_be_opted_in_and_thread_can_ask_for_everything(tmp_path, monkeypatch):
    project_id, folder, chat_id = _project_chat(tmp_path)
    # Not opted in yet.
    monkeypatch.setattr("distr.core.workflow.dev_auto_approve._settings", lambda: {"dev_routine_auto_approve_projects": []})
    client, _ = _client(monkeypatch)
    blocked = _request(client, chat_id, details={"path": f"{folder}/app.py"}, args_hash="not_opted")
    assert blocked["status"] == "pending"

    # Opted in, but this thread is set to Read only / ask first.
    careful_project, careful_folder, careful_chat = _project_chat(
        tmp_path, project_name="Careful Project", mode="careful"
    )
    _allow_project(monkeypatch, careful_project)
    careful = _request(client, careful_chat, details={"path": f"{careful_folder}/app.py"}, args_hash="careful")
    assert careful["status"] == "pending"

    # Ask-first autonomy also stays gated.
    approval_project, approval_folder, approval_chat = _project_chat(
        tmp_path, project_name="Approval Project", autonomy="approval"
    )
    _allow_project(monkeypatch, approval_project)
    approval = _request(client, approval_chat, details={"path": f"{approval_folder}/app.py"}, args_hash="approval")
    assert approval["status"] == "pending"


def test_repeated_failed_attempts_pause_auto_approval(tmp_path, monkeypatch):
    project_id, folder, chat_id = _project_chat(tmp_path)
    _allow_project(monkeypatch, project_id)
    client, _ = _client(monkeypatch)

    with get_session() as db:
        board = KanbanBoard(name="Routine Board")
        db.add(board)
        db.flush()
        lane = KanbanLane(board_id=board.id, name="In Progress", position=0)
        db.add(lane)
        db.flush()
        ticket = KanbanTicket(lane_id=lane.id, title="Routine ticket", position=0)
        db.add(ticket)
        db.flush()
        work_item = DevelopmentWorkItem(
            chat_id=chat_id,
            identity_key=f"routine:{chat_id}",
            source_type="prompt",
            project_id=project_id,
            local_ticket_id=ticket.id,
            ticket_title="Routine ticket",
        )
        db.add(work_item)
        db.add_all([
            KanbanTicketAuditEntry(ticket_id=ticket.id, execution_lane="development", status="failed",
                                   final_verdict="failed", summary="verification failed once"),
            KanbanTicketAuditEntry(ticket_id=ticket.id, execution_lane="development", status="blocked",
                                   final_verdict="blocked", summary="verification failed twice"),
        ])
        db.commit()

    paused = _request(client, chat_id, details={"path": f"{folder}/app.py"}, args_hash="after_failures")
    assert paused["status"] == "pending"


def test_dev_approval_notice_attaches_telegram_approve_deny_buttons(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(
        "distr.core.initiative.approval_notice.ask_once",
        lambda **kwargs: calls.append(kwargs) or {"surface": "telegram", "sent": True, "first": True},
    )
    row = SimpleNamespace(
        request_id="req_buttons_1",
        chat_id=4,
        tool="files",
        action="overwrite",
        summary="overwrite /tmp/project/app.py",
        status="pending",
        details_json="{}",
    )
    dev_approvals_route._notify_dev_approval_request(row)
    assert len(calls) == 1
    markup = calls[0]["reply_markup"]
    assert markup["inline_keyboard"][0][0]["callback_data"] == "devapr:approve:req_buttons_1"
    assert markup["inline_keyboard"][0][1]["callback_data"] == "devapr:deny:req_buttons_1"
    assert "Tap Approve or Deny" in calls[0]["text"]


def test_managed_closing_reply_notice_keeps_ui_only_review_text(monkeypatch):
    calls: list[dict] = []
    monkeypatch.setattr(
        "distr.core.initiative.approval_notice.ask_once",
        lambda **kwargs: calls.append(kwargs) or {"surface": "telegram", "sent": True, "first": True},
    )
    row = SimpleNamespace(
        request_id="req_managed_1",
        chat_id=4,
        tool="reply_delivery",
        action="email",
        summary="Send this reply on Email?",
        status="pending",
        details_json=json.dumps({"workflow": {"run_id": 1, "chat_id": 4, "turn_id": 5, "ticket_id": 9}}),
    )
    dev_approvals_route._notify_dev_approval_request(row)
    assert calls[0]["reply_markup"] is None
    assert "Open the Development thread" in calls[0]["text"]


def test_approval_notice_delivers_telegram_reply_markup(monkeypatch):
    from distr.core.initiative import approval_notice

    captured: list[dict] = []
    monkeypatch.setattr(
        "distr.core.initiative.outcome_flow.send_telegram",
        lambda text, **kwargs: captured.append({"text": text, **kwargs}) or True,
    )
    markup = {"inline_keyboard": [[{"text": "Approve", "callback_data": "devapr:approve:req_x"}]]}
    assert approval_notice._deliver("telegram", "spoken", "written", reply_markup=markup) is True
    assert captured[-1]["reply_markup"] == markup
    assert captured[-1]["require_toggle"] is False


def test_trusted_thread_auto_approves_routine_file_without_project_allowlist(tmp_path, monkeypatch):
    project_id, folder, chat_id = _project_chat(tmp_path, project_name="Trusted Project", mode="trusted")
    monkeypatch.setattr("distr.core.workflow.dev_auto_approve._settings", lambda: {"dev_routine_auto_approve_projects": []})
    client, _ = _client(monkeypatch)

    created = _request(client, chat_id, details={"path": f"{folder}/app.py"}, args_hash="trusted_1")

    assert created["status"] == "approved"
    assert created["details"]["_auto_approval"]["policy"] == "routine_files"
