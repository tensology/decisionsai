"""Main-chat bulk-job escalation through process_chat_input.

Flash stays the default for ordinary conversation. A 942-event calendar job
must leave the inline Flash loop, keep the start date, and report a
requested-vs-completed receipt.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from distr.core.agent.bulk_job_escalation import (
    detect_bulk_job,
    resolve_high_tier_route,
)
from distr.core.agent.services.llm.mixins.turn_activation import TurnActivationMixin
from distr.core.agent.tools.integrations.google_workspace_tool import GoogleWorkspaceTool


def _events(count: int) -> list[dict]:
    return [
        {
            "summary": f"Protocol Event {i}",
            "start_time": "2027-01-04T07:00:00",
            "end_time": "2027-01-04T07:15:00",
        }
        for i in range(count)
    ]


def _workspace_tool(created_ids: list[str] | None = None) -> GoogleWorkspaceTool:
    tool = GoogleWorkspaceTool()
    mock_conn = MagicMock()
    mock_conn.is_connected.return_value = True
    mock_conn.last_error = None

    def _fake_batch(events_chunk: list[dict]) -> list[dict]:
        rows = []
        for i, ev in enumerate(events_chunk):
            eid = f"ev_{ev.get('_batch_index', i)}"
            if created_ids is not None:
                created_ids.append(eid)
            rows.append(
                {
                    "index": ev.get("_batch_index", i),
                    "event_id": eid,
                    "summary": ev["summary"],
                }
            )
        return rows

    mock_conn.create_calendar_events_batch.side_effect = _fake_batch
    object.__setattr__(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", mock_conn)
    return tool


class _ChatService:
    """Minimal main-chat service that still enters through process_chat_input."""

    def __init__(self, tool: GoogleWorkspaceTool, events_file: str):
        self.chat_manager = None
        self._messages = [{"role": "system", "content": "sys"}]
        self._model_name = "deepseek/deepseek-v4.1-flash-1214"
        self._speaker_enabled = False
        self._cancelled = False
        self.event_queue = __import__("queue").Queue()
        self._tools_dict = {"google_workspace": tool}
        self._bulk_job_events_file = events_file
        self._bulk_job_settings = {
            "project_cli_high_backend": "antigravity",
            "project_cli_high_model": "gemini-4-neon-medium",
            "project_cli_high_model_provider": "google",
        }
        self._remembered_user_parameters = {}
        self.generated = False
        self.saved: list[str] = []

    def _get_provider_name(self) -> str:
        return "OpenRouter"

    def _arm_desktop_tts(self) -> None:
        return None

    def _ensure_user_message_persisted(self, *args, **kwargs):
        return None

    def _maybe_inject_rag_context(self, content: str) -> str:
        return content

    def _ground_state_question(self, text: str, content: str) -> str:
        return content

    def _apply_plan_step(self, text: str, content: str) -> str:
        return content

    def _ground_surface_conversation(self, text: str, content: str) -> str:
        return content

    async def _generate_response(self):
        self.generated = True
        return None

    async def _surface_model_error(self, *args, **kwargs):
        raise AssertionError("chat model should stay capable")


for _name in (
    "process_chat_input",
    "_activate_requested_chat_for_turn",
    "_inject_turn_side_context",
    "_maybe_finish_bulk_job_escalation",
    "_image_turn_content",
    "_format_vision_message",
    "_describe_image_for_text_model",
):
    setattr(_ChatService, _name, getattr(TurnActivationMixin, _name))


def test_detect_bulk_job_for_942_event_protocol_and_not_for_small_talk() -> None:
    assert detect_bulk_job(
        "Create all 942 calendar events for the 90-day protocol starting 4 January"
    )
    assert detect_bulk_job("What's the weather in Cape Town?") == ""
    assert detect_bulk_job("Create a calendar event tomorrow at 3") == ""
    assert detect_bulk_job("hello", premature_promise=True) == "premature_promise"
    assert detect_bulk_job("continue", tool_rounds=4) == "tool_rounds"


def test_high_tier_route_reads_configured_settings_not_a_hardcoded_flash_model() -> None:
    route = resolve_high_tier_route(
        {
            "project_cli_high_backend": "antigravity",
            "project_cli_high_model": "gemini-4-neon-medium",
            "project_cli_high_model_provider": "google",
        }
    )
    assert route.backend == "antigravity"
    assert route.model == "gemini-4-neon-medium"
    assert "flash" not in route.label()


@pytest.mark.asyncio
async def test_process_chat_input_keeps_flash_for_ordinary_conversation(tmp_path: Path) -> None:
    events_file = tmp_path / "unused.json"
    events_file.write_text("[]", encoding="utf-8")
    service = _ChatService(_workspace_tool(), str(events_file))
    await service.process_chat_input("What's on my calendar tomorrow?", skip_user_persist=True)
    task = getattr(service, "_generation_task", None)
    if task is not None:
        await task
    assert service.generated is True
    assert getattr(service, "_last_bulk_job_receipt", None) is None


@pytest.mark.asyncio
async def test_process_chat_input_escalates_942_event_calendar_job(tmp_path: Path) -> None:
    events_file = tmp_path / "protocol_942.json"
    events_file.write_text(json.dumps(_events(942)), encoding="utf-8")
    created: list[str] = []
    service = _ChatService(_workspace_tool(created), str(events_file))
    prompt = (
        "Create all 942 calendar events for the 90-day protocol. "
        f"Start on the 4th of January. events_file {events_file}"
    )
    await service.process_chat_input(prompt, skip_user_persist=True)
    assert service.generated is False
    receipt = service._last_bulk_job_receipt
    assert receipt.requested == 942
    assert receipt.completed == 942
    assert receipt.failed == 0
    assert receipt.parameters.get("start_date") == "2027-01-04"
    assert "gemini-4-neon-medium" in receipt.high_tier
    assistant = service._messages[-1]
    assert assistant["role"] == "assistant"
    assert "Requested 942, completed 942, failed 0." in assistant["content"]
    assert "start_date=2027-01-04" in assistant["content"]
    assert len(created) == 942
    progress = []
    while not service.event_queue.empty():
        progress.append(service.event_queue.get_nowait())
    assert any("Requested 942" in str(item) for item in progress)


@pytest.mark.asyncio
async def test_process_chat_input_reports_partial_receipt_when_batch_stops_early(tmp_path: Path) -> None:
    events_file = tmp_path / "protocol_12.json"
    events_file.write_text(json.dumps(_events(12)), encoding="utf-8")
    tool = GoogleWorkspaceTool()
    mock_conn = MagicMock()
    mock_conn.is_connected.return_value = True
    mock_conn.last_error = None

    def _one(events_chunk: list[dict]) -> list[dict]:
        first = events_chunk[0]
        return [{"index": first.get("_batch_index", 0), "event_id": "ev_0", "summary": first["summary"]}]

    mock_conn.create_calendar_events_batch.side_effect = _one
    object.__setattr__(tool, "_ensure_initialized", lambda: None)
    object.__setattr__(tool, "connector", mock_conn)
    service = _ChatService(tool, str(events_file))
    await service.process_chat_input(
        f"Create 12 calendar events for the protocol batch. events_file {events_file}",
        skip_user_persist=True,
    )
    receipt = service._last_bulk_job_receipt
    assert receipt.requested == 12
    assert receipt.completed == 1
    assert "PARTIAL: created 1 of 12" in service._messages[-1]["content"]
    assert service.generated is False
