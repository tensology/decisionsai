"""Multi-agent API: roster order, primary, orchestrator, profile edit, delete,
private memory, group threads (streamed NDJSON) and agent-to-agent messages."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import List, Optional

from fastapi import HTTPException
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)


class ReorderRequest(BaseModel):
    agent_ids: List[int]


class AgentUpdateRequest(BaseModel):
    name: Optional[str] = Field(default=None, max_length=80)
    role: Optional[str] = Field(default=None, max_length=4000)


class GroupCreateRequest(BaseModel):
    agent_ids: List[int]
    title: str = Field(default="", max_length=120)


class GroupMembersRequest(BaseModel):
    agent_ids: List[int]


class GroupUpdateRequest(BaseModel):
    title: Optional[str] = Field(default=None, max_length=120)
    agent_ids: Optional[List[int]] = None


class GroupMessageRequest(BaseModel):
    message: str = Field(min_length=1, max_length=20000)


class AgentMessageRequest(BaseModel):
    from_agent_id: int
    message: str = Field(min_length=1, max_length=20000)
    group_id: Optional[int] = None


def _bad(exc: Exception, status: int = 422):
    raise HTTPException(status, str(exc))


def register_agent_group_routes(router) -> None:
    from distr.core import agent_groups as ag

    def _emit_group_and_roster_push(kind: str, extra: dict | None = None) -> None:
        try:
            from distr.core.events import AGENT_GROUPS_UPDATED, CHAT_ROSTER_UPDATED, get_event_bus

            payload = {"action": kind, **(extra or {})}
            bus = get_event_bus()
            bus.publish(AGENT_GROUPS_UPDATED, payload)
            bus.publish(CHAT_ROSTER_UPDATED, payload)
        except Exception:
            pass

    @router.get("/agents")
    async def list_agents():
        return JSONResponse({"agents": await asyncio.to_thread(ag.list_agents)})

    @router.put("/agents/order")
    async def reorder_agents(body: ReorderRequest):
        try:
            res = await asyncio.to_thread(ag.reorder_agents, body.agent_ids)
            _emit_group_and_roster_push("reorder_agents")
            return JSONResponse({"agents": res})
        except ag.GroupError as exc:
            _bad(exc)

    @router.post("/agents/{agent_id}/primary")
    async def make_primary(agent_id: int):
        """Persist the primary. The page then loads its chat into the live runtime (load-in-agent)."""
        try:
            res = await asyncio.to_thread(ag.set_primary, agent_id)
            _emit_group_and_roster_push("make_primary", {"agent_id": agent_id})
            return JSONResponse({"primary_agent": res})
        except ag.GroupError as exc:
            _bad(exc, 404 if "not found" in str(exc) else 409)

    @router.patch("/agents/{agent_id}")
    async def update_agent(agent_id: int, body: AgentUpdateRequest):
        try:
            res = await asyncio.to_thread(ag.update_agent, agent_id, name=body.name, role=body.role)
            _emit_group_and_roster_push("update_agent", {"agent_id": agent_id})
            return JSONResponse({"agent": res})
        except ag.GroupError as exc:
            _bad(exc, 404)
        except ValueError as exc:
            _bad(exc)

    @router.delete("/agents/{agent_id}")
    async def delete_agent(agent_id: int):
        try:
            res = await asyncio.to_thread(ag.delete_agent, agent_id)
            _emit_group_and_roster_push("delete_agent", {"agent_id": agent_id})
            return JSONResponse(res)
        except ag.GroupError as exc:
            _bad(exc, 404 if "not found" in str(exc) else 409)

    @router.get("/agents/{agent_id}/memories")
    async def agent_memories(agent_id: int):
        from distr.core.memory.files import agent_memory_sections
        from distr.core.orchestrator_memory import list_agent_memories

        def load():
            notes = [{"id": f"note:{i}", "content": text} for i, text in enumerate(agent_memory_sections(agent_id))]
            learned = [{"id": f"learned:{m['memory_uid']}", "content": m["content"]} for m in list_agent_memories(agent_id)]
            return {"memories": notes + learned}

        return JSONResponse(await asyncio.to_thread(load))

    @router.delete("/agents/{agent_id}/memories")
    async def clear_agent_memories(agent_id: int, memory_id: Optional[str] = None):
        """Clear one memory (memory_id) or all of this agent's own memories. Shared memory is untouched."""
        from distr.core.memory.files import agent_memory_sections, write_agent_memory_sections
        from distr.core.orchestrator_memory import delete_agent_memories

        def clear():
            if memory_id is None:
                write_agent_memory_sections(agent_id, [])
                delete_agent_memories(agent_id)
                return
            kind, _, ref = memory_id.partition(":")
            if kind == "note" and ref.isdigit():
                sections = agent_memory_sections(agent_id)
                if int(ref) >= len(sections):
                    raise ag.GroupError("Memory not found.")
                del sections[int(ref)]
                write_agent_memory_sections(agent_id, sections)
            elif kind == "learned" and ref:
                if not delete_agent_memories(agent_id, ref):
                    raise ag.GroupError("Memory not found.")
            else:
                raise ag.GroupError("Memory not found.")

        try:
            await asyncio.to_thread(clear)
        except ag.GroupError as exc:
            _bad(exc, 404)
        return JSONResponse({"cleared": True})

    @router.post("/agents/{agent_id}/messages")
    async def agent_message(agent_id: int, body: AgentMessageRequest):
        """Agent-to-agent: from_agent_id sends to agent_id; returns the reply."""
        try:
            return JSONResponse(await asyncio.to_thread(
                ag.message_agent, body.from_agent_id, agent_id, body.message, group_id=body.group_id))
        except ag.GroupError as exc:
            _bad(exc)

    @router.get("/groups")
    async def list_groups():
        return JSONResponse({"groups": await asyncio.to_thread(ag.list_groups)})

    @router.post("/groups")
    async def create_group(body: GroupCreateRequest):
        try:
            res = await asyncio.to_thread(ag.create_group, body.agent_ids, body.title)
            _emit_group_and_roster_push("create_group")
            return JSONResponse({"group": res})
        except ag.GroupError as exc:
            _bad(exc)

    @router.get("/groups/{chat_id}")
    async def get_group(chat_id: int):
        try:
            return JSONResponse(await asyncio.to_thread(ag.group_messages, chat_id))
        except ag.GroupError as exc:
            _bad(exc, 404)

    @router.put("/groups/{chat_id}/members")
    async def set_members(chat_id: int, body: GroupMembersRequest):
        try:
            res = await asyncio.to_thread(ag.set_group_members, chat_id, body.agent_ids)
            _emit_group_and_roster_push("set_group_members", {"chat_id": chat_id})
            return JSONResponse({"group": res})
        except ag.GroupError as exc:
            _bad(exc)

    @router.patch("/groups/{chat_id}")
    async def update_group(chat_id: int, body: GroupUpdateRequest):
        try:
            res = await asyncio.to_thread(ag.update_group, chat_id, title=body.title, agent_ids=body.agent_ids)
            _emit_group_and_roster_push("update_group", {"chat_id": chat_id})
            return JSONResponse({"group": res})
        except ag.GroupError as exc:
            _bad(exc, 404 if "not found" in str(exc).lower() else 422)

    @router.delete("/groups/{chat_id}")
    async def archive_group(chat_id: int):
        try:
            await asyncio.to_thread(ag.archive_group, chat_id)
            _emit_group_and_roster_push("archive_group", {"chat_id": chat_id})
        except ag.GroupError as exc:
            _bad(exc, 404)
        return JSONResponse({"archived": True})

    @router.post("/groups/{chat_id}/messages")
    async def post_group_message(chat_id: int, body: GroupMessageRequest):
        """Stream the turn as NDJSON: message, start/token/done per agent, capped, end."""
        import queue
        import threading

        def check():
            from distr.core.db import Chat, get_session

            with get_session() as session:
                root = session.get(Chat, chat_id)
                if not root or root.is_archived or not ag.is_group_chat(session, chat_id):
                    raise ag.GroupError("Group not found.")

        try:
            await asyncio.to_thread(check)
        except ag.GroupError as exc:
            _bad(exc, 404)
        cancel_event = threading.Event()
        events = ag.stream_turn_queue(chat_id, body.message, cancel_event=cancel_event)

        async def body_iter():
            try:
                while True:
                    try:
                        event = events.get_nowait()
                    except queue.Empty:
                        try:
                            event = await asyncio.to_thread(events.get, True, 0.15)
                        except queue.Empty:
                            continue
                    if event is None:
                        return
                    yield json.dumps(event, ensure_ascii=False) + "\n"
            finally:
                cancel_event.set()

        return StreamingResponse(body_iter(), media_type="application/x-ndjson")
