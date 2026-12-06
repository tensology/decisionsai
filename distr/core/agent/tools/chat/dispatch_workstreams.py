"""Oracle tool: dispatch_workstreams (parallel workstream fan-out into Development threads)."""

from __future__ import annotations

import asyncio
import json
from typing import Any, List, Optional, Union

from langchain.tools import BaseTool
from pydantic import BaseModel, Field


class WorkstreamSpecInput(BaseModel):
    title: str = Field(description="Short imperative workstream title (2 to 6 plain words).")
    instruction: str = Field(description="Complete, self-contained instruction for this workstream's Development thread.")
    project_id: Optional[int] = Field(default=None, description="Optional target project id for this workstream.")
    thread_id: Optional[int] = Field(default=None, description="Optional existing Development thread id to reuse.")


class DispatchWorkstreamsInput(BaseModel):
    workstreams: List[Union[WorkstreamSpecInput, dict[str, Any]]] = Field(
        description="2 to 6 independent workstreams to run in parallel across Development threads."
    )
    project_id: Optional[int] = Field(
        default=None,
        description="Optional default project id applied to workstreams that omit project_id.",
    )
    chat_id: Optional[int] = Field(
        default=None,
        description="Optional parent chat id whose live progress checklist tracks the workstreams.",
    )


DISPATCH_WORKSTREAMS_DESCRIPTION = (
    "Split a large multi-part request into 2 to 6 independent parallel Development threads and track every "
    "workstream live in the parent chat's progress checklist. Use when the user asks for multiple separable "
    "workstreams (such as frontend + backend + tests, or tasks across different projects) that can run concurrently. "
    "Each workstream gets a durable Development thread and automatically marks its row done or failed in the parent "
    "checklist when it finishes."
)


def _coerce_specs(raw: Any) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    for entry in raw or []:
        if hasattr(entry, "model_dump"):
            items.append(entry.model_dump())
        elif hasattr(entry, "dict"):
            items.append(entry.dict())
        elif isinstance(entry, dict):
            items.append(dict(entry))
    return items


class DispatchWorkstreamsTool(BaseTool):
    name: str = "dispatch_workstreams"
    description: str = DISPATCH_WORKSTREAMS_DESCRIPTION
    args_schema: type[BaseModel] = DispatchWorkstreamsInput

    def __init__(self, chat_manager: Any = None, **kwargs: Any):
        super().__init__(**kwargs)
        object.__setattr__(self, "_chat_manager", chat_manager)

    def _resolve_chat_id(self, explicit_chat_id: Optional[int]) -> Optional[int]:
        if explicit_chat_id is not None:
            try:
                cid = int(explicit_chat_id)
                if cid > 0:
                    return cid
            except (TypeError, ValueError):
                pass
        manager = getattr(self, "_chat_manager", None)
        if manager is not None and hasattr(manager, "get_current_chat"):
            try:
                cid = manager.get_current_chat()
                if cid is not None and int(cid) > 0:
                    return int(cid)
            except Exception:
                pass
        return None

    def _run(
        self,
        workstreams: List[Union[WorkstreamSpecInput, dict[str, Any]]],
        project_id: Optional[int] = None,
        chat_id: Optional[int] = None,
        **_: object,
    ) -> str:
        from distr.core.workflow.workstream_fanout import dispatch_parallel_workstreams

        parent_chat_id = self._resolve_chat_id(chat_id)
        result = dispatch_parallel_workstreams(
            parent_chat_id,
            _coerce_specs(workstreams),
            default_project_id=project_id,
            start_watcher=True,
        )
        return json.dumps(result, ensure_ascii=False)

    async def _arun(
        self,
        workstreams: List[Union[WorkstreamSpecInput, dict[str, Any]]],
        project_id: Optional[int] = None,
        chat_id: Optional[int] = None,
        **_: object,
    ) -> str:
        return await asyncio.to_thread(self._run, workstreams, project_id, chat_id)
