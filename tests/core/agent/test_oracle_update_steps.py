"""Tests for Oracle update_steps tool, multi-step planning, and chat steps API."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from distr.core.agent.plan_step import is_multi_step_request, plan_instruction, with_plan_step
from distr.core.agent.tool_retriever import ALWAYS_ON_NAMES
from distr.core.agent.tools.chat.update_steps import StepItemInput, UpdateStepsTool
from distr.core.agent.tools.loader import TOOL_DESCRIPTIONS, TOOL_REGISTRY


def test_update_steps_registered_and_always_on() -> None:
    assert "update_steps" in ALWAYS_ON_NAMES
    assert "dispatch_workstreams" in ALWAYS_ON_NAMES
    assert TOOL_REGISTRY["UpdateStepsTool"] == ("chat.update_steps", "UpdateStepsTool")
    assert TOOL_REGISTRY["DispatchWorkstreamsTool"] == ("chat.dispatch_workstreams", "DispatchWorkstreamsTool")
    assert "UpdateStepsTool" in TOOL_DESCRIPTIONS
    assert "DispatchWorkstreamsTool" in TOOL_DESCRIPTIONS


def test_update_steps_tool_persists_and_broadcasts_for_active_chat() -> None:
    manager = SimpleNamespace(get_current_chat=lambda: 42)
    tool = UpdateStepsTool(chat_manager=manager)
    saved_calls = []

    def _fake_save(chat_id, raw_steps, *, focus=None, broadcast=True):
        saved_calls.append((chat_id, raw_steps, focus, broadcast))
        return [
            {"id": "step-1", "title": "Audit operational screens", "status": "in_progress"},
            {"id": "step-2", "title": "Rebuild itinerary layout", "status": "pending"},
        ]

    with patch("distr.core.turn_runtime.thread_steps.save_thread_steps", side_effect=_fake_save):
        raw = tool._run(
            steps=[
                StepItemInput(title="Audit operational screens", status="in_progress"),
                StepItemInput(title="Rebuild itinerary layout", status="pending"),
            ],
            focus="Auditing route builder backend and operational pages",
        )

    payload = json.loads(raw)
    assert payload["ok"] is True
    assert payload["chat_id"] == 42
    assert payload["focus"] == "Auditing route builder backend and operational pages"
    assert payload["total"] == 2
    assert payload["completed"] == 0
    assert "no background job started" in payload["note"].lower()
    assert saved_calls and saved_calls[0][0] == 42 and saved_calls[0][2] == "Auditing route builder backend and operational pages" and saved_calls[0][3] is True


def test_update_steps_tool_omits_note_when_all_steps_done() -> None:
    manager = SimpleNamespace(get_current_chat=lambda: 42)
    tool = UpdateStepsTool(chat_manager=manager)
    done_steps = [
        {"id": "step-1", "title": "Draft ticket", "status": "done"},
        {"id": "step-2", "title": "Copy to clipboard", "status": "done"},
    ]
    with patch("distr.core.turn_runtime.thread_steps.save_thread_steps", return_value=done_steps):
        raw = tool._run(steps=done_steps)
    payload = json.loads(raw)
    assert payload["ok"] is True
    assert payload["persisted"] is True
    assert payload["completed"] == 2
    assert "note" not in payload


def test_plan_step_skips_direct_clipboard_write_requests() -> None:
    prompt = (
        "Write up a ticket that's orientated around this for me to put into anti-gravity "
        "so that it can look at this in cut room and build it out and put it in my clipboard."
    )
    assert is_multi_step_request(prompt) is False


def test_update_steps_tool_handles_missing_chat_without_crashing() -> None:
    tool = UpdateStepsTool(chat_manager=None)
    raw = tool._run(
        steps=[
            {"title": "Inspect routes", "status": "done"},
            {"title": "Run tests", "status": "in_progress"},
        ]
    )
    payload = json.loads(raw)
    assert payload["ok"] is False
    assert payload["persisted"] is False
    assert payload["chat_id"] is None
    assert payload["completed"] == 1
    assert payload["total"] == 2
    assert "no background job started" in payload["note"].lower()


def test_plan_step_detects_large_multi_sentence_ui_request() -> None:
    prompt = (
        "I want you to use the taste skill, impeccable skill, and audit every single screen "
        "so there is no clutter. Rebuild the itinerary layout and tighten spacing site-wide. "
        "Verify tests and deploy to production."
    )
    assert is_multi_step_request(prompt) is True
    wrapped, planned = with_plan_step(prompt, prompt)
    assert planned is True
    assert "[PLAN FIRST]" in wrapped
    assert "update_steps" in plan_instruction()


def test_emit_chat_stream_finished_finalizes_chat_steps() -> None:
    from distr.core.agent.services.llm.mixins.context_prompt import ContextPromptMixin

    class _Dummy(ContextPromptMixin):
        def __init__(self):
            self._active_chat_stream_id = 77
            self._chat_stream_terminal_emitted = False
            self.event_queue = None

    dummy = _Dummy()
    finalized = []

    with (
        patch(
            "distr.core.turn_runtime.thread_steps.finalize_thread_steps",
            side_effect=lambda cid, status: finalized.append((cid, status)),
        ),
        patch("distr.core.agent.services.llm.mixins.context_prompt.signal_manager") as mock_sig,
    ):
        ok = dummy._emit_chat_stream_finished("All done.", status="completed")

    assert ok is True
    assert finalized == [(77, "completed")]
    mock_sig.chat_stream_finished.emit.assert_called_once_with(77)


def test_chat_steps_http_routes_get_and_put() -> None:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from distr.gui.web.routes.chat.crud_routes import register_crud_routes

    app = FastAPI()
    register_crud_routes(app)
    client = TestClient(app)

    expected = [
        {"id": "step-1", "title": "Audit screens", "status": "done"},
        {"id": "step-2", "title": "Rebuild itinerary", "status": "in_progress"},
    ]
    state = {
        "steps": expected,
        "focus": "Rebuilding itinerary layout",
        "started_at": "2026-12-06T08:00:00+00:00",
    }
    with (
        patch("distr.core.turn_runtime.thread_steps.load_thread_steps_state", return_value=state),
        patch("distr.core.turn_runtime.thread_steps.save_thread_steps", return_value=expected) as mock_save,
    ):
        get_resp = client.get("/agent-conversations/12/steps")
        assert get_resp.status_code == 200
        assert get_resp.json() == {"chat_id": 12, **state}

        put_resp = client.put(
            "/agent-conversations/12/steps",
            json={"steps": expected, "focus": "Rebuilding itinerary layout"},
        )
        assert put_resp.status_code == 200
        assert put_resp.json() == {"chat_id": 12, **state}
        mock_save.assert_called_once_with(
            12, expected, focus="Rebuilding itinerary layout", broadcast=True
        )


def test_parallel_workstream_fanout_dispatches_and_syncs_parent_steps() -> None:
    from distr.core.workflow.workstream_fanout import (
        dispatch_parallel_workstreams,
        sync_workstream_batch_once,
    )

    created_threads = []
    dispatched = []
    saved_updates = []

    def _ensure(**kwargs):
        tid = 500 + len(created_threads) + 1
        created_threads.append((tid, kwargs))
        return tid

    def _send(tid, instruction):
        dispatched.append((tid, instruction))
        return {"started": True, "thread_id": tid, "job_id": f"job-{tid}"}

    def _save(cid, steps, *, focus=None, broadcast=True):
        saved_updates.append((cid, steps, focus, broadcast))
        return steps

    result = dispatch_parallel_workstreams(
        parent_chat_id=99,
        workstreams=[
            {"title": "Audit frontend screens", "instruction": "Audit all UI screens."},
            {"title": "Fix backend API", "instruction": "Fix route validation bugs."},
        ],
        default_project_id=7,
        start_watcher=False,
        _ensure_thread=_ensure,
        _send_instruction=_send,
        _save_steps=_save,
    )

    assert result["ok"] is True
    assert result["started"] == 2
    assert result["failed"] == 0
    assert len(created_threads) == 2
    assert len(dispatched) == 2
    assert len(saved_updates) == 1
    assert saved_updates[0][2] == "Running 2 of 2 workstreams in parallel"

    # Simulate first child finishing and second failing
    states = {501: {"status": "completed"}, 502: {"status": "failed"}}
    all_done = sync_workstream_batch_once(
        99,
        result["workstreams"],
        _state_reader=lambda tid: states[tid],
        _save_steps=_save,
    )
    assert all_done is True
    assert len(saved_updates) == 2
    statuses = [step["status"] for step in saved_updates[1][1]]
    assert statuses == ["done", "failed"]
    assert "1/2" in saved_updates[1][2]
