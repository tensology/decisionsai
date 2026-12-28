"""Telegram commands for project execution backends."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import re
import threading
from pathlib import Path
from typing import Any, Callable

from distr.core.human_engagement import human_project_label

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TelegramProjectCommand:
    kind: str
    backend_id: str = ""
    instruction: str = ""
    project_hint: str = ""


_STATUS_PATTERNS = (
    r"^/workload$",
    r"^/agent-status$",
    r"^/dev-status$",
    r"^workload$",
    r"^what('?s| is) running\??$",
    r"^what('?s| is) active\??$",
    r"^where am i with (the )?workload\??$",
    r"^what (is|are) (codex|cursor) (doing|working on)\??$",
    r"^show (active )?(codex|cursor|project )?(work|runs|sessions)\.?$",
)


def resolve_topic_project_hint(
    chat_id: Any,
    topic_id: Any = None,
    *,
    topic_router: Any = None,
) -> str:
    """Return the bound project slug for a Telegram Forum Topic, or '' if unbound."""
    if chat_id is None:
        return ""
    try:
        from distr.core.integrations.telegram.topic_project_router import topic_project_router

        router = topic_router if topic_router is not None else topic_project_router
        binding = router.resolve_binding(chat_id, topic_id)
        return binding.project_slug if binding is not None else ""
    except Exception:
        return ""


def parse_project_control_command(
    text: str,
    *,
    default_project_hint: str = "",
) -> TelegramProjectCommand | None:
    raw = (text or "").strip()
    if not raw:
        return None
    lowered = raw.lower().strip()
    fallback_hint = _clean_project_hint(default_project_hint)

    if any(re.search(pattern, lowered) for pattern in _STATUS_PATTERNS):
        return TelegramProjectCommand(kind="status", project_hint=fallback_hint)

    try:
        from distr.core.agent.ticket_intent import classify_ticket_intent

        if classify_ticket_intent(raw).kind == "ide_conversation":
            return None
    except Exception:
        pass

    project_hint = _extract_project_hint(raw) or fallback_hint
    natural = _parse_natural_dispatch(raw, project_hint=project_hint)
    if natural:
        return natural

    command_specs = [
        ("codex", "codex", r"^/(?:codex)\s+(.+)$"),
        ("codex", "codex", r"^(?:codex|ask codex|tell codex|send to codex|run codex)\s+(?:to\s+)?(.+)$"),
        ("cursor", "cursor", r"^/(?:cursor-cli|cursor cli)\s+(.+)$"),
        ("cursor", "cursor", r"^(?:cursor cli|ask cursor cli|tell cursor cli|send to cursor cli)\s+(?:to\s+)?(.+)$"),
        ("cursor", "cursor", r"^/(?:cursor)\s+(.+)$"),
        ("cursor", "cursor", r"^(?:cursor|ask cursor|tell cursor|send to cursor|run cursor)\s+(?:to\s+)?(.+)$"),
    ]
    for _name, backend_id, pattern in command_specs:
        match = re.search(pattern, raw, flags=re.IGNORECASE | re.DOTALL)
        if match:
            instruction = (match.group(1) or "").strip()
            if instruction:
                return TelegramProjectCommand(kind="dispatch", backend_id=backend_id, instruction=instruction, project_hint=project_hint)
    return None


def _extract_project_hint(text: str) -> str:
    for pattern in (
        r"\b(?:in|for)\s+(?:the\s+)?(.+?)\s+project\b",
        r"\bproject\s+(.+?)(?:\s+(?:to|that|which|and)\b|[?.!,]|$)",
    ):
        match = re.search(pattern, text or "", flags=re.IGNORECASE | re.DOTALL)
        if match:
            return _clean_project_hint(match.group(1))
    return ""


def _clean_project_hint(value: str) -> str:
    text = (value or "").strip(" \t\r\n'\"`.,!?")
    text = re.sub(r"\s+", " ", text)
    return text


def _clean_instruction(value: str) -> str:
    text = (value or "").strip(" \t\r\n'\"`")
    text = re.sub(r"^[?.!,;:\s]+", "", text)
    text = re.sub(r"^(?:basically|please|just)\s+", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _parse_natural_dispatch(raw: str, *, project_hint: str = "") -> TelegramProjectCommand | None:
    text = raw or ""
    backend_match = re.search(r"\b(codex|cursor)\b", text, flags=re.IGNORECASE)
    if not backend_match or not project_hint:
        return None
    backend_id = backend_match.group(1).lower()

    project_match = re.search(r"\bproject\b", text, flags=re.IGNORECASE)
    tail = text[project_match.end():] if project_match else text[backend_match.end():]
    instruction = ""
    for pattern in (
        r"\basks?\s+(?:it|codex|cursor|them)\s+to\s+(.+)$",
        r"\btell\s+(?:it|codex|cursor|them)\s+to\s+(.+)$",
        r"\binstruct\s+(?:it|codex|cursor|them)\s+to\s+(.+)$",
        r"\bto\s+(.+)$",
    ):
        match = re.search(pattern, tail, flags=re.IGNORECASE | re.DOTALL)
        if match:
            instruction = _clean_instruction(match.group(1))
            break

    if not instruction:
        # Fall back to the whole request minus the project target. This keeps
        # natural voice phrasing usable while still preserving the user's intent.
        without_target = re.sub(
            r"\b(?:in|for)\s+(?:the\s+)?.+?\s+project\b",
            "",
            text,
            count=1,
            flags=re.IGNORECASE | re.DOTALL,
        )
        instruction = _clean_instruction(without_target)

    if not instruction:
        return None
    return TelegramProjectCommand(
        kind="dispatch",
        backend_id=backend_id,
        instruction=instruction,
        project_hint=project_hint,
    )


def handle_project_control_message(
    manager: Any,
    text: str,
    *,
    start_thread: Callable[..., threading.Thread] | None = None,
) -> bool:
    command = parse_project_control_command(text)
    if not command:
        return False
    if command.kind == "status":
        manager.send_to_telegram(build_project_workload_status())
        return True
    if command.kind == "dispatch":
        _start_dispatch(manager, command, start_thread=start_thread)
        return True
    return False


def _start_dispatch(
    manager: Any,
    command: TelegramProjectCommand,
    *,
    start_thread: Callable[..., threading.Thread] | None = None,
) -> None:
    project = _resolve_project(command.project_hint)
    label = _backend_label(command.backend_id)
    if not project:
        manager.send_to_telegram("Specify one exact project name or folder. The current target is missing or ambiguous.")
        return
    project_label = human_project_label(
        getattr(project, "name", ""),
        workspace_path=getattr(project, "folder_location", ""),
        surface=command.backend_id,
    )
    if not (getattr(project, "folder_location", "") or "").strip():
        manager.send_to_telegram(f"{project_label} has no folder path set.")
        return

    try:
        expected_scope = _project_scope(project)
    except ValueError as exc:
        manager.send_to_telegram(str(exc))
        return
    manager.send_to_telegram(f"Sending that to {label} for {project_label}.")

    def _runner() -> None:
        ide_session_id: int | None = None
        ide_chat_id: int | None = None
        board_id_override: int | None = None
        try:
            try:
                raw_board_id = getattr(project, "kanban_board_id", None)
                board_id_override = int(raw_board_id) if raw_board_id else None
            except Exception:
                board_id_override = None

            try:
                from distr.core.ide_bridge import record_ide_event

                bridge = record_ide_event(
                    source=command.backend_id,
                    cwd=project.folder_location or "",
                    project_id=int(project.id),
                    event_type=f"{command.backend_id}_prompt_submitted",
                    status="observed",
                    input_text=command.instruction,
                    message=command.instruction,
                    allow_chat_creation=False,
                )
                session_data = (bridge.get("session") or {}) if isinstance(bridge, dict) else {}
                ide_session_id = int(session_data.get("id")) if str(session_data.get("id") or "").isdigit() else None
                ide_chat_id = int(bridge.get("chat_id")) if str(bridge.get("chat_id") or "").isdigit() else None
            except Exception as exc:
                logger.warning("[Telegram] Could not create IDE bridge session for %s: %s", label, exc, exc_info=True)

            result = asyncio.run(
                _dispatch_project_task(
                    project.id,
                    command,
                    board_id_override=board_id_override,
                    expected_scope=expected_scope,
                )
            )
            try:
                from distr.core.ide_bridge import record_ide_event

                record_ide_event(
                    source=command.backend_id,
                    cwd=project.folder_location or "",
                    project_id=int(project.id),
                    session_id=ide_session_id,
                    chat_id=ide_chat_id,
                    event_type=(
                        f"{command.backend_id}_completed"
                        if result.success
                        else f"{command.backend_id}_failed"
                    ),
                    status="completed" if result.success else "failed",
                    output_text=result.output if result.success else (result.error or result.output),
                    message=result.output if result.success else (result.error or result.output),
                    evidence={
                        "engine": getattr(result, "engine", ""),
                        "execution_session_id": getattr(result, "execution_session_id", None),
                    },
                    allow_chat_creation=False,
                )
            except Exception as exc:
                logger.warning("[Telegram] Could not record IDE bridge result for %s: %s", label, exc, exc_info=True)
            if result.success:
                manager.send_to_telegram(_success_message(label, project_label, result))
            else:
                manager.send_to_telegram(
                    f"{label} could not start or finish that run: {result.error or result.output or 'No detail returned.'}"
                )
        except Exception as exc:
            logger.error("[Telegram] Project backend dispatch failed: %s", exc, exc_info=True)
            manager.send_to_telegram(f"{label} dispatch failed: {exc}")

    thread_factory = start_thread or threading.Thread
    thread = thread_factory(target=_runner, daemon=True)
    thread.start()


async def _dispatch_project_task(
    project_id: int,
    command: TelegramProjectCommand,
    board_id_override: int | None = None,
    expected_scope: tuple | None = None,
):
    from distr.core.db import get_session
    from distr.core.db.projects import Project
    from distr.core.project_cli_backends import run_project_task

    with get_session() as session:
        project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == int(project_id)).first()
        if not project:
            raise ValueError(f"Project #{project_id} not found")
        selected_scope = _project_scope(project,session=session)
        if expected_scope is not None and selected_scope != expected_scope:
            raise ValueError('The project folder or board changed before work started. Review the target and retry.')
        if board_id_override is not None and board_id_override != selected_scope[2]:
            raise ValueError('The selected board no longer belongs to this project. Review the target and retry.')
        if not Path(project.folder_location or '').expanduser().is_dir():
            raise ValueError('The selected project folder is unavailable.')
        session.expunge(project)
    result = await run_project_task(
            project,
            command.instruction,
            origin="telegram",
            backend_id_override=command.backend_id,
            board_id_override=board_id_override,
        )
    with get_session() as session:
        current = session.query(Project).filter(Project.deleted_at.is_(None),Project.id==int(project_id)).first()
        try:
            current_scope=_project_scope(current,session=session) if current is not None else None
        except ValueError:
            current_scope=None
        if current_scope != selected_scope:
            raise ValueError('The project scope changed while work was running. Review the original run result before continuing.')
    return result


def _project_scope(project,*,session=None) -> tuple:
    from distr.core.db import get_session
    from distr.core.db.kanban import KanbanBoard
    folder=str(getattr(project,'folder_location','') or '').strip()
    board_id=getattr(project,'kanban_board_id',None)
    if board_id is not None and session is None:
        with get_session() as db:return _project_scope(project,session=db)
    board_scope=None
    if board_id is not None:
        board=session.get(KanbanBoard,int(board_id))
        if board is None or board.archived:
            raise ValueError('The selected project board is missing or archived. Review its board link before starting work.')
        # This is a routing default, not exclusive project ownership. Shared
        # boards remain valid, but a later routing change invalidates old work.
        board_scope=board.default_project_id
    return (int(project.id),str(Path(folder).expanduser().resolve()) if folder else '',
            board_id,board_scope)


def _resolve_active_project():
    from distr.core.db import get_session
    from distr.core.db.kanban import KanbanBoard
    from distr.core.db.projects import Project

    with get_session() as session:
        project = (
            session.query(Project).filter(Project.deleted_at.is_(None))
            .filter(Project.in_use == True)  # noqa: E712
            .order_by(Project.modified_date.desc())
            .all()
        )
        if project:
            if len(project)!=1:return None
            session.expunge(project[0])
            return project[0]
        board = (
            session.query(KanbanBoard)
            .filter(KanbanBoard.in_use == True, KanbanBoard.default_project_id.isnot(None))  # noqa: E712
            .all()
        )
        board_projects={row.default_project_id for row in board}
        if len(board_projects)==1:
            project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == next(iter(board_projects))).first()
            if project:
                session.expunge(project)
                return project
        return None


def _resolve_project(project_hint: str = ""):
    if not (project_hint or "").strip():
        return _resolve_active_project()

    hint = _clean_project_hint(project_hint).lower()
    from distr.core.db import get_session
    from distr.core.db.projects import Project

    with get_session() as session:
        projects = session.query(Project).filter(Project.deleted_at.is_(None)).all()
        exact=[project for project in projects if hint==(project.name or '').strip().lower()
               or hint==str(project.id) or hint==f'#{project.id}'
               or hint==(project.folder_location or '').strip().lower()]
        if len(exact)==1:
            project=exact[0];session.expunge(project);return project
        matches = [project for project in projects if hint in (project.name or '').lower()
                   or hint == Path(project.folder_location or '').name.lower()]
        if not exact and len(matches)==1:
            project = matches[0]
            session.expunge(project)
            return project
    return None


def build_project_workload_status(limit: int = 6) -> str:
    try:
        from distr.core.developer_context import build_developer_context

        context = build_developer_context().to_prompt_text(max_chars=1800)
        if context.strip():
            return _clean_status_text(context)
    except Exception as exc:
        logger.warning("[Telegram] Could not build project workload status: %s", exc, exc_info=True)
    return "I could not read the current project workload right now."


def _clean_status_text(text: str) -> str:
    lines = []
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("- debug_mode") or stripped.startswith("- cwd") or stripped.startswith("- current_chat_id"):
            continue
        stripped = stripped.replace("Developer workflow context:", "Current project workload:")
        stripped = stripped.replace("live_agent_context:", "live context:")
        lines.append(stripped)
    return "\n".join(lines) or "No active project work is visible right now."


def _backend_label(backend_id: str) -> str:
    return {
        "codex": "Codex",
        "cursor": "Cursor CLI",
    }.get(backend_id, backend_id or "the coding agent")


def _success_message(label: str, project_name: str, result: Any) -> str:
    output = (getattr(result, "output", "") or "").strip()
    if getattr(result,'waits_for_human',False):
        return f"{label} needs your input for {project_name}." + (f'\n\n{output[:1800]}' if output else '')
    if output:
        return f"{label} finished the run for {project_name}.\n\n{output[:1800]}"
    return f"{label} finished the run for {project_name}."
