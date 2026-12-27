"""
Actions routes — /actions/*, /last-chat-id
"""
import asyncio
from fastapi import Request, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel
from typing import Optional
import json
from pathlib import Path

from ._shared import ActionUpdate, ActionCreate, route_handler


class BasejumpHandoffRequest(BaseModel):
    execute: bool = False
    params: Optional[dict[str, str]] = None


class ActionStepsUpdate(BaseModel):
    steps: list[dict]


def _snapshot_action_state() -> dict:
    """Build the unified recording + playback state payload."""
    recorder_host, playback_service = _get_desktop_action_hosts()
    rec_state = (
        recorder_host.get_recording_state()
        if recorder_host and hasattr(recorder_host, "get_recording_state")
        else {
            "recording": False,
            "recording_starting": False,
            "paused": False,
            "action_id": None,
            "step_id": None,
            "waiting_for_name_id": None,
        }
    )
    play_state = (
        playback_service.get_playback_state()
        if playback_service and hasattr(playback_service, "get_playback_state")
        else {
            "playing": False,
            "paused": False,
            "action_id": None,
            "action_title": None,
        }
    )
    return {
        **rec_state,
        "playing": play_state["playing"],
        "playing_paused": play_state["paused"],
        "playing_action_id": play_state["action_id"],
        "playing_action_title": play_state["action_title"],
    }


def _get_desktop_action_hosts():
    """Return (recorder_host, action_playback_service) if running inside the desktop app."""
    try:
        from PySide6.QtWidgets import QApplication
        app = QApplication.instance()
        if app is None:
            return None, None
        return getattr(app, "recorder_host", None), getattr(app, "action_playback_service", None)
    except Exception:
        return None, None


class LastChatIdUpdate(BaseModel):
    last_chat_id: Optional[int] = None


def register_routes(router, templates):

    @router.get("/actions")
    @route_handler("load actions", fallback={"detail": "Failed to load actions"})
    async def get_actions_list():
        """Get list of actions, ordered by last run (then modified)."""
        from distr.core.db import get_session, Action
        from sqlalchemy import desc, nulls_last
        with get_session() as session:
            actions = session.query(Action).order_by(
                nulls_last(desc(Action.last_run_date)),
                desc(Action.modified_date)
            ).all()
            return JSONResponse([{
                "id": a.id, "title": a.title or "",
                "description": a.description or "",
                "additional_trigger_words": a.additional_trigger_words or "[]",
                "is_instruction": bool(a.is_instruction) if a.is_instruction is not None else False,
                "instruction_text": a.instruction_text or "",
                "recording_filename": a.recording_filename or "",
                "last_run_date": a.last_run_date.isoformat() if a.last_run_date else None,
            } for a in actions])

    @router.get("/actions/state")
    @route_handler("load action state")
    async def get_actions_state():
        """Return live recording and playback state from desktop hosts."""
        return JSONResponse(_snapshot_action_state())

    @router.get("/actions/events")
    async def stream_actions_state(request: Request):
        """Server-Sent Events stream for live recording and playback state."""
        async def _event_gen():
            last_payload = None
            ticks = 0
            try:
                while True:
                    if await request.is_disconnected():
                        break
                    snap = _snapshot_action_state()
                    encoded = json.dumps(snap, sort_keys=True)
                    if encoded != last_payload:
                        last_payload = encoded
                        yield f"event: state\ndata: {encoded}\n\n"
                        ticks = 0
                    else:
                        ticks += 1
                        if ticks >= 30:  # ~15s keepalive
                            yield ": keepalive\n\n"
                            ticks = 0
                    await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                return

        return StreamingResponse(
            _event_gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "X-Accel-Buffering": "no",
            },
        )

    @router.post("/actions/start-recording")
    @route_handler("start recording")
    async def start_action_recording_api(request: Request):
        """Request to start action recording (emits signal for desktop app)."""
        from distr.core.signals import signal_manager
        recorder_host, _ = _get_desktop_action_hosts()
        if recorder_host and hasattr(recorder_host, "is_recording_active") and recorder_host.is_recording_active():
            raise HTTPException(status_code=409, detail="Recording is already in progress")
        body = await request.json() if request.headers.get("content-type", "").startswith("application/json") else {}
        action_id = body.get("action_id")
        title = (body.get("title") or "").strip() if isinstance(body, dict) else ""
        if action_id is not None:
            signal_manager.start_action_recording_with_id.emit(int(action_id))
        elif title and hasattr(signal_manager, "start_action_recording_with_title"):
            signal_manager.start_action_recording_with_title.emit(title)
        else:
            signal_manager.start_action_recording.emit()
        return JSONResponse({"success": True})

    @router.post("/actions/stop-recording")
    @route_handler("stop recording")
    async def stop_action_recording_api():
        """Request to stop action recording."""
        from distr.core.signals import signal_manager
        recorder_host, _ = _get_desktop_action_hosts()
        if recorder_host and hasattr(recorder_host, "is_recording_active") and not recorder_host.is_recording_active():
            raise HTTPException(status_code=400, detail="No recording is currently active")
        signal_manager.stop_action_recording.emit()
        return JSONResponse({"success": True})

    @router.get("/actions/{action_id}/semantic")
    @route_handler("compile semantic action")
    async def get_action_semantic(action_id: int):
        """Return the compiled semantic step list, Basejump commands, and Context & Order Log."""
        from distr.core.actions.basejump_bridge import build_basejump_handoff
        try:
            packet = build_basejump_handoff(action_id)
            return JSONResponse(packet)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.put("/actions/{action_id}/steps")
    @route_handler("save semantic action steps")
    async def save_action_steps_api(action_id: int, payload: ActionStepsUpdate):
        """Persist edited, reordered, deleted, or parameterized semantic steps for an action."""
        from distr.core.actions.basejump_bridge import save_edited_steps
        try:
            updated = save_edited_steps(action_id, payload.steps)
            return JSONResponse({"success": True, **updated})
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.post("/actions/{action_id}/steps/{step_index}/test")
    @route_handler("test single semantic action step")
    async def test_single_action_step_api(action_id: int, step_index: int):
        """Execute a single semantic step (1-based) through SafetyGate + desktop_acting_lease."""
        from distr.core.actions.basejump_bridge import build_basejump_handoff
        from distr.core.actions.player_worker import _execute_semantic_step, _release_all
        from distr.core.safety.acting_lease import ActingLeaseError, desktop_acting_lease
        from distr.core.safety.computer_gate import contains_hard_deny_text

        try:
            packet = build_basejump_handoff(action_id)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        steps = packet.get("steps") or []
        if step_index < 1 or step_index > len(steps):
            raise HTTPException(status_code=404, detail=f"Step {step_index} not found")
        step_dict = steps[step_index - 1]
        if step_dict.get("kind") == "type":
            reason = contains_hard_deny_text(str((step_dict.get("params") or {}).get("text") or ""))
            if reason:
                raise HTTPException(status_code=403, detail=f"Blocked by SafetyGate ({reason})")
        if step_dict.get("kind") == "prompt_secret":
            return JSONResponse({"success": True, "outcome": "paused_for_secret", "step_index": step_index})

        try:
            from pynput import keyboard as _kb, mouse as _ms
            with desktop_acting_lease.hold("action-step-test", task_label=f"action {action_id} step {step_index}", ttl_s=30.0):
                kc, mc = _kb.Controller(), _ms.Controller()
                pk, pb = set(), set()
                try:
                    outcome = _execute_semantic_step(step_dict, kc, mc, pk, pb, speed=1.0)
                finally:
                    _release_all(kc, mc, pk, pb)
            return JSONResponse({"success": True, "outcome": outcome, "step_index": step_index})
        except ActingLeaseError as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @router.post("/actions/{action_id}/handoff-basejump")
    @route_handler("handoff action to basejump")
    async def handoff_action_basejump_api(action_id: int, payload: Optional[BasejumpHandoffRequest] = None):
        """Sync a recorded action to Basejump RoutineStore and optionally dispatch it for live interpretation."""
        from distr.core.actions.basejump_bridge import handoff_action_to_basejump
        from distr.core.signals import get_agent_event_queue
        execute = bool(payload.execute) if payload is not None else False
        params = payload.params if payload is not None else None
        try:
            packet = handoff_action_to_basejump(
                action_id,
                event_queue=get_agent_event_queue(),
                execute=execute,
                params=params,
            )
            return JSONResponse({"success": True, **packet})
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @router.get("/actions/{action_id}")
    @route_handler("load action")
    async def get_action_by_id(action_id: int):
        """Get a single action by id."""
        from distr.core.db import get_session, Action
        with get_session() as session:
            action = session.query(Action).filter(Action.id == action_id).first()
            if not action:
                raise HTTPException(status_code=404, detail="Action not found")
            return JSONResponse({
                "id": action.id, "title": action.title or "",
                "description": action.description or "",
                "additional_trigger_words": action.additional_trigger_words or "[]",
                "is_instruction": bool(action.is_instruction) if action.is_instruction is not None else False,
                "instruction_text": action.instruction_text or "",
                "recording_filename": action.recording_filename or "",
                "last_run_date": action.last_run_date.isoformat() if action.last_run_date else None,
            })

    @router.post("/actions")
    @route_handler("create action")
    async def create_action(payload: ActionCreate):
        """Create a new action."""
        from distr.core.db import get_session, Action
        from datetime import datetime
        with get_session() as session:
            action = Action(
                title=(payload.title or "New Action").strip(),
                description=(payload.description or "").strip(),
                additional_trigger_words=payload.additional_trigger_words or "[]",
                is_instruction=payload.is_instruction,
                instruction_text=payload.instruction_text if payload.is_instruction else None,
                action="{}", recording_filename=None,
                created_date=datetime.utcnow(), modified_date=datetime.utcnow(),
            )
            session.add(action)
            session.commit()
            session.refresh(action)
            return JSONResponse({"id": action.id, "success": True})

    @router.put("/actions/{action_id}")
    @route_handler("update action")
    async def update_action(action_id: int, payload: ActionUpdate):
        """Update an action by id."""
        from distr.core.db import get_session, Action
        from datetime import datetime
        with get_session() as session:
            action = session.query(Action).filter(Action.id == action_id).first()
            if not action:
                raise HTTPException(status_code=404, detail="Action not found")
            if payload.title is not None:
                action.title = payload.title
            if payload.description is not None:
                action.description = payload.description
            if payload.additional_trigger_words is not None:
                action.additional_trigger_words = payload.additional_trigger_words
            if payload.is_instruction is not None:
                action.is_instruction = payload.is_instruction
                if not payload.is_instruction:
                    action.instruction_text = None
            if payload.instruction_text is not None and action.is_instruction:
                action.instruction_text = payload.instruction_text
            action.modified_date = datetime.utcnow()
            session.commit()
            return JSONResponse({"success": True})

    @router.post("/actions/{action_id}/play")
    @route_handler("play action")
    async def play_action_api(action_id: int):
        """Play an action by id. Updates last_run_date."""
        from distr.core.db import get_session, Action
        from distr.core.signals import signal_manager
        from datetime import datetime
        with get_session() as session:
            action = session.query(Action).filter(Action.id == action_id).first()
            if not action:
                raise HTTPException(status_code=404, detail="Action not found")
            action.last_run_date = datetime.utcnow()
            session.commit()
            if hasattr(signal_manager, "play_action_by_id"):
                signal_manager.play_action_by_id.emit(action.id)
            else:
                name = (action.title or "").strip()
                if not name:
                    words = []
                    try:
                        words = json.loads(action.additional_trigger_words or "[]")
                    except Exception:
                        pass
                    name = (words[0] if words else "") or ("action_" + str(action_id))
                signal_manager.play_action_by_name.emit(name)
        return JSONResponse({"success": True})

    @router.post("/actions/stop")
    @route_handler("stop action")
    async def stop_action_api():
        """Stop any action currently playing (mirrors the StopAction tool)."""
        from distr.core.signals import get_agent_event_queue
        queue = get_agent_event_queue()
        if queue is None:
            raise HTTPException(status_code=503, detail="Action playback service is unavailable")
        try:
            queue.put(('stop_action', {}), block=False)
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"Could not stop the action: {exc}")
        return JSONResponse({"success": True})

    @router.delete("/actions/{action_id}")
    @route_handler("delete action")
    async def delete_action(action_id: int):
        """Delete an action by id and remove its unreferenced recording file."""
        from distr.core.db import get_session, Action
        from distr.core.paths import RECORDINGS_DIR
        recording_filename = None
        still_referenced = False
        with get_session() as session:
            action = session.query(Action).filter(Action.id == action_id).first()
            if not action:
                raise HTTPException(status_code=404, detail="Action not found")
            recording_filename = (action.recording_filename or "").strip() or None
            session.delete(action)
            session.commit()
            if recording_filename:
                still_referenced = (
                    session.query(Action)
                    .filter(Action.recording_filename == recording_filename)
                    .first()
                    is not None
                )
        if recording_filename and not still_referenced:
            try:
                rec_path = (Path(RECORDINGS_DIR) / recording_filename).resolve()
                rec_dir = Path(RECORDINGS_DIR).resolve()
                if rec_path.parent == rec_dir and rec_path.exists():
                    rec_path.unlink()
            except Exception:
                pass
        return JSONResponse({"success": True})

    @router.put("/last-chat-id", include_in_schema=False)
    @router.put("/last-agent-conversation", summary="Remember the last viewed agent conversation")
    @route_handler("save last_chat_id")
    async def set_last_chat_id(body: LastChatIdUpdate):
        """Persist the viewed chat ID so refresh can restore the open thread.

        This does not change the live/starred agent (agent_current_chat_id).
        """
        from distr.core.services.settings_service import update_setting
        update_setting("last_chat_id", body.last_chat_id)
        return JSONResponse({"success": True, "last_chat_id": body.last_chat_id})
