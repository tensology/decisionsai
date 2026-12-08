"""Compatibility runtime for the existing project CLI harnesses."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from distr.core.turn_runtime.verification import tool_exit_code

from distr.core.turn_runtime.contracts import (
    CancellationToken,
    SteeringChannel,
    TurnEvent,
    TurnEventKind,
    TurnEventSink,
    TurnCancelled,
    TurnRequest,
    TurnResult,
    TurnStatus,
)


class CliHarnessTurnRuntime:
    """Adapt Pi, Codex, Claude, and other CLI workers to the Turn Runtime contract."""

    runtime_id = "cli_harness"

    @staticmethod
    def _changed_files(item: dict[str, Any]) -> list[dict[str, Any]]:
        changes = item.get("changes") if isinstance(item.get("changes"), list) else []
        if not changes and (item.get("path") or item.get("file")):
            changes = [item]
        files: list[dict[str, Any]] = []
        for change in changes:
            if not isinstance(change, dict):
                continue
            path = str(change.get("path") or change.get("file") or change.get("filename") or "").strip()
            if not path:
                continue
            patch = str(change.get("diff") or change.get("patch") or "")
            additions = change.get("additions")
            deletions = change.get("deletions")
            files.append(
                {
                    "path": path,
                    "additions": (
                        int(additions)
                        if isinstance(additions, int)
                        else sum(1 for line in patch.splitlines() if line.startswith("+") and not line.startswith("+++"))
                    ),
                    "deletions": (
                        int(deletions)
                        if isinstance(deletions, int)
                        else sum(1 for line in patch.splitlines() if line.startswith("-") and not line.startswith("---"))
                    ),
                }
            )
        return files

    @staticmethod
    def _mcp_summary(item: dict[str, Any], title: str) -> str:
        """Readable summary for MCP results: what was called, its text, and any screenshots."""
        args = item.get("arguments")
        if isinstance(args, str):
            try:
                import json as _json
                args = _json.loads(args)
            except Exception:
                args = {"input": args}
        intent = ""
        if isinstance(args, dict):
            for key in ("description", "purpose", "action", "url", "query", "code", "command", "input"):
                val = args.get(key)
                if isinstance(val, str) and val.strip():
                    intent = val.strip().splitlines()[0][:200]
                    break
        result = item.get("result")
        if isinstance(result, dict) and "structured_content" in result and not result.get("content"):
            result = result.get("structured_content")
        content = result.get("content") if isinstance(result, dict) else result
        texts: list[str] = []
        images = 0
        if isinstance(content, list):
            for part in content:
                if not isinstance(part, dict):
                    continue
                kind = str(part.get("type") or "").lower()
                if kind == "image":
                    images += 1
                elif kind == "text" and str(part.get("text") or "").strip():
                    texts.append(str(part["text"]).strip())
        elif isinstance(content, str):
            texts.append(content.strip())
        lines = [f"{title}: {intent}" if intent else title]
        if images:
            lines.append(f"Captured {images} screenshot{'s' if images != 1 else ''}.")
        if texts:
            lines.append(" ".join(texts)[:700])
        error = item.get("error")
        if error:
            msg = error.get("message") if isinstance(error, dict) else error
            lines.append(f"Error: {msg}")
        return "\n".join(lines)

    @staticmethod
    def _item_tool(item: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
        item_type = str(item.get("type") or "").strip().lower()
        details: dict[str, Any] = {
            "call_id": str(item.get("id") or item.get("call_id") or ""),
            "item_type": item_type,
        }
        if item_type == "command_execution":
            details["command"] = str(item.get("command") or "")
            return "run_command", "Command", details
        if item_type in {"file_change", "file_edit", "patch"}:
            details["files"] = CliHarnessTurnRuntime._changed_files(item)
            return "apply_patch", "File edit", details
        if item_type in {"web_search", "browser", "browser_check"}:
            return "browser_check", "Browser check", details
        if item_type in {"mcp_tool_call", "tool_call"}:
            tool = str(item.get("tool") or item.get("name") or "mcp_tool")
            server = str(item.get("server") or "").strip()
            details["server"] = server
            label = tool.replace("_", " ").title()
            if server:
                label = f"{server.replace('_', ' ').title()} · {label}"
            return tool, label, details
        if "agent" in item_type or "collab" in item_type:
            name = str(item.get("agent_name") or item.get("name") or "Code reviewer")
            details["agent_name"] = name
            return "review_agent", name, details
        title = str(item.get("name") or item_type or "Development action")
        return item_type or "development_action", title.replace("_", " ").title(), details

    async def execute(
        self,
        request: TurnRequest,
        *,
        on_event: TurnEventSink | None = None,
        cancellation: CancellationToken | None = None,
        steering: SteeringChannel | None = None,
    ) -> TurnResult:
        from distr.core.project_cli_backends.harness import HarnessContext, dispatch_harness

        token = cancellation or CancellationToken()
        token.raise_if_cancelled()

        # Anti-loop guard (18 Nov: 80+ Read/Grep/Ls calls, no edit, until the owner
        # stopped it by hand). Counts read-only tool events between changes.
        from distr.core.agent.loop_guard import ReadLoopGuard, is_harness_read

        read_guard = ReadLoopGuard.for_development()
        outer_on_event = on_event

        def on_event(event: TurnEvent) -> None:  # noqa: F811 - wraps the caller's sink
            if outer_on_event:
                outer_on_event(event)
            if event.kind != TurnEventKind.TOOL_COMPLETED or read_guard.tripped:
                return
            details = dict(event.details or {})
            read = is_harness_read(event.tool_name or "", details)
            if read is None:
                return
            verdict = read_guard.observe(
                event.tool_name or "", {"call": details.get("command") or details.get("call_id") or ""}, read=read
            )
            if verdict and outer_on_event:
                outer_on_event(
                    TurnEvent(
                        kind=TurnEventKind.STATUS,
                        status=TurnStatus.WORKING if verdict == "nudge" else TurnStatus.FAILED,
                        summary=(
                            f"{read_guard.consecutive_reads} reads in a row without a change."
                            if verdict == "nudge"
                            else read_guard.stop_message("development")
                        ),
                        runtime_id=self.runtime_id,
                        tool_name="",
                        details={"read_loop_guard": verdict, "consecutive_reads": read_guard.consecutive_reads},
                    )
                )
            if verdict == "stop":
                # Unwinds the harness stream like a user stop, but is reported
                # as a guard stop (see the except below), not "stopped by the user".
                raise ReadLoopStopped(read_guard.reason)

        from distr.core.turn_runtime.thread_steps import extract_steps_from_tool_call, save_thread_steps

        def _sync_harness_steps(
            tool_name: str,
            arguments: Any = None,
            result: Any = None,
            *,
            item: dict[str, Any] | None = None,
        ) -> None:
            chat_id = request.scope.chat_id
            if not chat_id:
                return
            extracted = extract_steps_from_tool_call(tool_name, arguments, result, item=item)
            if extracted:
                try:
                    save_thread_steps(int(chat_id), extracted, broadcast=True)
                except Exception:
                    pass

        def relay(raw: dict[str, Any]) -> None:
            token.raise_if_cancelled()
            summary = str(
                raw.get("summary") or raw.get("message") or raw.get("type") or "Working"
            )[:1000]
            raw_type = str(raw.get("type") or "").lower()
            assistant_event = raw.get("assistantMessageEvent")
            if (
                raw_type == "message_update"
                and isinstance(assistant_event, dict)
                and assistant_event.get("type") == "text_delta"
            ):
                delta = str(assistant_event.get("delta") or "")
                if on_event and delta:
                    on_event(
                        TurnEvent(
                            kind=TurnEventKind.OUTPUT_DELTA,
                            status=TurnStatus.WORKING,
                            summary="Writing an update.",
                            runtime_id=self.runtime_id,
                            output_delta=delta,
                            execution_session_id=(
                                int(raw["execution_session_id"])
                                if raw.get("execution_session_id")
                                else None
                            ),
                        )
                    )
                return
            if raw_type in {"item.started", "item.completed"} and isinstance(raw.get("item"), dict):
                item = dict(raw["item"])
                item_type = str(item.get("type") or "").lower()
                if item_type == "agent_message":
                    text = str(item.get("text") or "")
                    if on_event and raw_type == "item.completed" and text:
                        on_event(
                            TurnEvent(
                                kind=TurnEventKind.OUTPUT_DELTA,
                                status=TurnStatus.WORKING,
                                summary="Writing an update.",
                                runtime_id=self.runtime_id,
                                output_delta=text,
                                execution_session_id=(
                                    int(raw["execution_session_id"])
                                    if raw.get("execution_session_id")
                                    else None
                                ),
                            )
                        )
                    return
                if item_type in {"todo_list", "plan", "plan_update", "steps"}:
                    _sync_harness_steps(item_type, item=item)
                    return
                if item_type == "reasoning":
                    summary = str(item.get("text") or item.get("summary") or "Thinking through the request.")[:1000]
                    raw_type = "status"
                else:
                    tool_name, title, details = self._item_tool(item)
                    _sync_harness_steps(tool_name, item.get("arguments"), item.get("result"), item=item)
                    failed = str(item.get("status") or "").lower() in {
                        "failed",
                        "error",
                    } or bool(item.get("error")) or tool_exit_code(item) not in (None, 0)
                    code = tool_exit_code(item)
                    if code is not None:
                        details['exit_code'] = code
                    details.update(
                        {
                            "title": title,
                            "status": (
                                "error" if failed else str(item.get("status") or "success")
                            ),
                        }
                    )
                    item_summary = (
                        self._mcp_summary(item, title)[:1000]
                        if item_type in {"mcp_tool_call", "tool_call"} and not item.get("summary")
                        else None
                    ) or str(
                        item.get("summary")
                        or item.get("aggregated_output")
                        or item.get("result")
                        or title
                    ).strip()[:1000]
                    if on_event:
                        on_event(
                            TurnEvent(
                                kind=(
                                    TurnEventKind.TOOL_STARTED
                                    if raw_type == "item.started"
                                    else TurnEventKind.TOOL_COMPLETED
                                ),
                                status=(
                                    TurnStatus.WORKING
                                    if raw_type == "item.started"
                                    else TurnStatus.FAILED
                                    if failed
                                    else TurnStatus.UPDATING
                                ),
                                summary=item_summary,
                                runtime_id=self.runtime_id,
                                tool_name=tool_name,
                                execution_session_id=(
                                    int(raw["execution_session_id"])
                                    if raw.get("execution_session_id")
                                    else None
                                ),
                                details=details,
                            )
                        )
                    return
            if raw_type in {"agent_start", "agent_end"}:
                backend = str(raw.get("backend") or request.route.backend_id or "Development").strip()
                role = str(request.route.adapter_options.get("step_role") or "").strip().lower()
                if role in {"review", "validation"}:
                    title = "Code reviewer"
                elif backend.lower() == "cursor":
                    title = "Cursor"
                else:
                    title = f"{backend.replace('_', ' ').title()} worker"
                details = {
                    "call_id": f"worker:{backend}",
                    "title": title,
                    "agent_name": title,
                    "status": "success",
                    # Lifecycle of the harness worker that runs inside the outer
                    # development-agent event; consumers merge it into that row.
                    "worker_lifecycle": True,
                    "harness": backend,
                    "model": str(request.route.model or ""),
                }
                if on_event:
                    on_event(
                        TurnEvent(
                            kind=(
                                TurnEventKind.TOOL_STARTED
                                if raw_type == "agent_start"
                                else TurnEventKind.TOOL_COMPLETED
                            ),
                            status=(
                                TurnStatus.WORKING
                                if raw_type == "agent_start"
                                else TurnStatus.UPDATING
                            ),
                            summary=(
                                f"{title} "
                                f"{'started' if raw_type == 'agent_start' else 'finished'}."
                            ),
                            runtime_id=self.runtime_id,
                            tool_name=(
                                "review_agent"
                                if role in {"review", "validation"}
                                else "cursor_agent"
                                if backend.lower() == "cursor"
                                else "development_agent"
                            ),
                            execution_session_id=(
                                int(raw["execution_session_id"])
                                if raw.get("execution_session_id")
                                else None
                            ),
                            details=details,
                        )
                    )
                return
            if raw_type in {"tool_execution_start", "tool_execution_end", "tool_start", "tool_end"}:
                tool_payload = raw.get("tool") if isinstance(raw.get("tool"), dict) else {}
                tool_name = str(
                    raw.get("toolName")
                    or raw.get("tool_name")
                    or raw.get("name")
                    or tool_payload.get("name")
                    or (raw.get("tool") if isinstance(raw.get("tool"), str) else "")
                    or "tool"
                ).strip() or "tool"
                title = tool_name.replace("_", " ").title()
                call_id = str(raw.get("toolCallId") or raw.get("call_id") or raw.get("id") or tool_name)
                started = raw_type.endswith("start")
                args = raw.get("args") if isinstance(raw.get("args"), dict) else {}
                result = raw.get("result") if isinstance(raw.get("result"), dict) else {}
                _sync_harness_steps(tool_name, args, result, item=raw)
                output = "\n".join(str(part.get("text") or "") for part in result.get("content", [])
                                   if isinstance(part, dict) and part.get("type") == "text")
                code = tool_exit_code(result)
                failed = bool(raw.get("isError")) or bool(result.get("isError")) or code not in (None, 0)
                if on_event:
                    on_event(
                        TurnEvent(
                            kind=TurnEventKind.TOOL_STARTED if started else TurnEventKind.TOOL_COMPLETED,
                            status=TurnStatus.WORKING if started else TurnStatus.FAILED if failed else TurnStatus.UPDATING,
                            summary=str(raw.get("summary") or f"{title} {'started' if started else 'finished'}."),
                            runtime_id=self.runtime_id,
                            tool_name=tool_name,
                            execution_session_id=(
                                int(raw["execution_session_id"])
                                if raw.get("execution_session_id")
                                else None
                            ),
                            details={
                                "call_id": call_id,
                                "title": title,
                                "status": "running" if started else "error" if failed else "success",
                                "backend": str(request.route.backend_id or ""),
                                **({'exit_code': code} if code is not None else {}),
                                **({'pipefail': True} if (result.get('details') or {}).get('pipefail') is True else {}),
                                **({'errexit': True} if (result.get('details') or {}).get('errexit') is True else {}),
                                **({"command": str(args["command"])[:8000]} if args.get("command") else {}),
                                **({"output": output[:8000]} if output else {}),
                            },
                        )
                    )
                return
            if raw_type in {"plan_update", "todo_list", "steps_update", "thread_steps"}:
                _sync_harness_steps(raw_type, raw, item=raw)
                return
            if raw_type in {"heartbeat", "status"} and str(request.route.backend_id or "").lower() in {
                "cursor",
                "claude_code",
            }:
                summary = str(
                    raw.get("summary")
                    or raw.get("message")
                    or f"{str(request.route.backend_id or 'Harness').replace('_', ' ').title()} is working…"
                )[:1000]
            command = raw.get("command") if raw_type == "command_start" else None
            if isinstance(command, list):
                command = " ".join(str(part) for part in command)
            if on_event:
                on_event(
                    TurnEvent(
                        kind=TurnEventKind.STATUS,
                        status=TurnStatus.WORKING,
                        summary=summary,
                        runtime_id=self.runtime_id,
                        tool_name="",
                        execution_session_id=(
                            int(raw["execution_session_id"])
                            if raw.get("execution_session_id")
                            else None
                        ),
                        details={
                            **dict(raw),
                            **({"command": str(command)} if command else {}),
                            "backend": str(request.route.backend_id or ""),
                        },
                    )
                )

        route = request.route
        options = dict(route.adapter_options)
        if route.provider:
            options["model_provider"] = route.provider
        image_paths = inline_image_paths(request.metadata.get("attachments") or [])
        if image_paths:
            options["development_image_paths"] = image_paths
        if request.autonomy_level == "plan":
            options["read_only_expected"] = True
        if request.metadata.get("automation_id"):
            options["automation_id"] = request.metadata["automation_id"]
        try:
            handle = await dispatch_harness(
                HarnessContext(
                    project=request.project,
                    instruction=request.instruction,
                    backend_id=route.backend_id,
                    chat_id=request.scope.chat_id,
                    model=route.model,
                    ticket_id=request.scope.ticket_id,
                    board_id=request.scope.board_id,
                    ticket_complexity=request.complexity,
                    codex_reasoning_effort=str(options.get("reasoning_effort") or ""),
                    codex_service_tier=str(options.get("service_tier") or ""),
                    origin="development",
                    on_event=relay,
                    required_capabilities=list(request.required_capabilities),
                    adapter_options=options,
                    turn_id=request.scope.turn_id,
                    cancel_requested=lambda: token.cancelled,
                )
            )
        except ReadLoopStopped:
            handle = None
        if read_guard.tripped and not token.cancelled:
            session_id = getattr(handle, "execution_session_id", None)
            if session_id:
                from distr.core.kanban.project_execution import cancel_execution_session

                try:
                    cancel_execution_session(session_id)
                except Exception:
                    pass
            return TurnResult(
                success=False,
                status="failed",
                runtime_id=self.runtime_id,
                backend_id=route.backend_id,
                model=route.model,
                output="",
                error=read_guard.stop_message("development"),
                execution_session_id=session_id,
                evidence={"read_loop_guard": read_guard.reason, "total_reads": read_guard.total_reads},
            )
        if token.cancelled:
            from distr.core.kanban.project_execution import cancel_execution_session

            cancel_execution_session(handle.execution_session_id)
            token.raise_if_cancelled()
        result = handle.result
        from distr.core.project_cli_backends.contracts import normalize_execution_result

        outcome = normalize_execution_result(result)
        return TurnResult(
            success=outcome.success,
            status=outcome.status,
            runtime_id=self.runtime_id,
            backend_id=route.backend_id,
            model=route.model,
            output=str((result.output if result else "") or ""),
            error=outcome.error,
            waits_for_human=outcome.waits_for_human,
            execution_session_id=handle.execution_session_id,
            evidence={**dict(getattr(handle, "evidence", {}) or {}),
                      **dict(outcome.evidence),
                      **({"proposal_error": (getattr(result, "diagnostics", {}) or {}).get("proposal_error")}
                         if options.get("proposal_only") else {})},
        )


class ReadLoopStopped(TurnCancelled):
    """The Development read-loop guard stopped a harness run that was not progressing."""


_INLINE_IMAGE_TYPES = {"image/jpeg", "image/jpg", "image/png", "image/gif", "image/webp"}


def inline_image_paths(attachments: list[Any]) -> list[str]:
    """Return turn image attachments a CLI harness can pass as direct image input."""
    paths: list[str] = []
    for item in attachments or []:
        if not isinstance(item, dict):
            continue
        mime_type = str(item.get("mime_type") or "").split(";", 1)[0].strip().lower()
        path = Path(str(item.get("path") or "")).expanduser()
        try:
            usable = mime_type in _INLINE_IMAGE_TYPES and path.is_absolute() and path.is_file() and path.stat().st_size <= 8 * 1024 * 1024
        except OSError:
            usable = False
        if usable and str(path) not in paths:
            paths.append(str(path))
    return paths[:8]
