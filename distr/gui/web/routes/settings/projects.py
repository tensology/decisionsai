"""
Projects routes — /projects/*, /browse-folder
"""
from fastapi import HTTPException, File, UploadFile, Form, Request, WebSocket, WebSocketDisconnect
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse
from starlette.requests import ClientDisconnect
from typing import Optional, Any
from pathlib import Path
from dataclasses import dataclass, field
from collections import deque
import asyncio
import json
import os
import shutil
import subprocess
import sys
import re
import time
import urllib.error
import urllib.request

from distr.core.terminals.service import _attach_process_usage, _backend_id_for_project, _coerce_optional_int, _discover_project_server_processes, _managed_process_tree_pids, _path_is_within, _process_memory_bytes, _resolve_terminal_overview_llm, _stop_discovered_project_process

from ._shared import logger, ProjectUpdate, ContextItemCreate, ContextItemUpdate, PROJECT_UPLOADS_DIR
from distr.core.kanban.lifecycle import ensure_delivery_lanes, ensure_project_boards


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[5]




def _normalize_default_project_editor(value: Any) -> str:
    editor = str(value or "").strip().lower()
    return editor if editor in {"codex", "cursor"} else "codex"


def _project_create_backend(body: dict[str, Any]) -> str:
    explicit = str(body.get("coding_backend") or "").strip().lower()
    if explicit:
        return explicit
    # The editor used to open a project is a separate preference from the
    # project's execution backend. New projects retain the established Pi
    # backend unless the caller explicitly selects another worker.
    return "pi"








def _project_folder_open_command(folder: str, platform_name: str | None = None) -> tuple[list[str], str]:
    """Return the native file-manager command and its user-facing name."""
    platform_name = platform_name or sys.platform
    if platform_name == "darwin":
        return ["open", folder], "Finder"
    if platform_name == "win32":
        return ["explorer", folder], "Explorer"
    return ["xdg-open", folder], "File Manager"












@dataclass
class _SharedProjectTerminalSession:
    project_id: int
    backend_id: str
    replay_buffer: deque = field(default_factory=lambda: deque(maxlen=80))
    listeners: set[asyncio.Queue] = field(default_factory=set)
    running_task: Optional[asyncio.Task] = None
    assistant_buffer: str = ""
    last_activity: float = field(default_factory=time.time)

    def is_alive(self) -> bool:
        return bool(self.running_task and not self.running_task.done())

    def snapshot(self) -> list[dict[str, Any]]:
        items = list(self.replay_buffer)
        if self.assistant_buffer.strip():
            items.append({"role": "assistant", "content": self.assistant_buffer})
        return items


_PROJECT_TERMINAL_SESSIONS: dict[tuple[int, str], _SharedProjectTerminalSession] = {}


def _project_terminal_session_key(project_id: int, backend_id: str) -> tuple[int, str]:
    return int(project_id), str(backend_id or "").strip()


def _get_project_terminal_session(
    project_id: int,
    backend_id: str,
    *,
    create: bool = True,
) -> Optional[_SharedProjectTerminalSession]:
    key = _project_terminal_session_key(project_id, backend_id)
    session = _PROJECT_TERMINAL_SESSIONS.get(key)
    if session or not create:
        return session
    session = _SharedProjectTerminalSession(project_id=int(project_id), backend_id=str(backend_id or "").strip())
    _PROJECT_TERMINAL_SESSIONS[key] = session
    return session


def _project_terminal_publish(session: _SharedProjectTerminalSession, event_dict: dict[str, Any]) -> None:
    session.last_activity = time.time()
    evt_type = str((event_dict or {}).get("type") or "").strip()
    if evt_type == "message_end":
        message = event_dict.get("message") or {}
        role = str(message.get("role") or "").strip()
        content = message.get("content") or ""
        if role == "user" and content:
            session.replay_buffer.append({"role": "user", "content": content})
    elif evt_type == "message_update":
        assistant_event = event_dict.get("assistantMessageEvent") or {}
        assistant_type = str(assistant_event.get("type") or "").strip()
        if assistant_type == "text_delta":
            session.assistant_buffer += str(assistant_event.get("delta") or "")
        elif assistant_type == "done":
            if session.assistant_buffer.strip():
                session.replay_buffer.append({"role": "assistant", "content": session.assistant_buffer})
            session.assistant_buffer = ""
    elif evt_type == "error":
        message = str(event_dict.get("message") or "").strip()
        if message:
            session.replay_buffer.append({"role": "assistant", "content": message})
            session.assistant_buffer = ""

    stale = []
    for queue in list(session.listeners):
        try:
            queue.put_nowait(event_dict)
        except Exception:
            stale.append(queue)
    for queue in stale:
        session.listeners.discard(queue)


def _project_terminal_replay_text(entries: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    for entry in entries or []:
        role = str((entry or {}).get("role") or "").strip()
        content = entry.get("content") if isinstance(entry, dict) else ""
        content = str(content or "").strip()
        if not content:
            continue
        if role == "user":
            lines.append(f"> {content}")
        elif role == "assistant":
            lines.append(content)
        else:
            lines.append(content)
    return "\n\n".join(lines).strip()


def _codex_plugin_candidates() -> list[Path]:
    from distr.core.plugins import CODEX_PLUGIN_NAME, codex_ide_source

    codex_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    agents_home = Path(os.environ.get("AGENTS_HOME") or (Path.home() / ".agents"))
    return [
        codex_ide_source(),
        Path.home() / "plugins" / CODEX_PLUGIN_NAME,
        codex_home / "plugins" / CODEX_PLUGIN_NAME,
        agents_home / "plugins" / CODEX_PLUGIN_NAME,
    ]


def _codex_plugin_state() -> dict:
    candidates = _codex_plugin_candidates()
    found = next((p for p in candidates if (p / ".codex-plugin" / "plugin.json").exists()), None)
    return {
        "available": bool(found),
        "path": str(found or candidates[0]),
        "candidates": [str(p) for p in candidates],
        "manifest_exists": bool(found),
    }


def _cursor_plugin_candidates() -> list[Path]:
    from distr.core.plugins import CURSOR_PLUGIN_NAME, cursor_ide_source

    cursor_home = Path(os.environ.get("CURSOR_HOME") or (Path.home() / ".cursor"))
    return [
        cursor_ide_source(),
        cursor_home / "plugins" / "local" / CURSOR_PLUGIN_NAME,
        Path.home() / "plugins" / CURSOR_PLUGIN_NAME,
    ]


def _cursor_plugin_state() -> dict:
    candidates = _cursor_plugin_candidates()
    found = next((p for p in candidates if (p / ".cursor-plugin" / "plugin.json").exists()), None)
    return {
        "available": bool(found),
        "path": str(found or candidates[0]),
        "candidates": [str(p) for p in candidates],
        "manifest_exists": bool(found),
    }


def _codex_environment_available() -> bool:
    codex_home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    agents_home = Path(os.environ.get("AGENTS_HOME") or (Path.home() / ".agents"))
    return bool(shutil.which("codex") or codex_home.exists() or agents_home.exists())


def _cursor_environment_available() -> bool:
    cursor_home = Path(os.environ.get("CURSOR_HOME") or (Path.home() / ".cursor"))
    return bool(shutil.which("cursor") or shutil.which("cursor-agent") or cursor_home.exists())


def _install_local_codex_plugin() -> dict:
    """Install/register the repo-local DecisionsAI Codex plugin for local Codex."""
    from distr.core.project_cli_backends import get_backend

    status = get_backend("codex").setup_status().to_dict()
    if not _codex_environment_available():
        return {
            "installed": False,
            "skipped": True,
            "reason": (
                "Codex environment was not detected. Install Codex first or run "
                "scripts/setup_project_clis.sh codex, then retry plugin setup."
            ),
            "backend": status,
            "plugin": _codex_plugin_state(),
        }

    from distr.core.plugins import CODEX_PLUGIN_NAME, codex_ide_source

    source = codex_ide_source()
    installer = source / "scripts" / "install_local.py"
    manifest = source / ".codex-plugin" / "plugin.json"
    if not manifest.exists() or not installer.exists():
        return {
            "installed": False,
            "skipped": True,
            "reason": "DecisionsAI Codex plugin source was not found in this checkout.",
            "backend": status,
            "plugin": _codex_plugin_state(),
        }

    target = Path.home() / "plugins" / CODEX_PLUGIN_NAME
    marketplace = Path.home() / ".agents" / "plugins" / "marketplace.json"
    try:
        result = subprocess.run(
            [sys.executable, str(installer)],
            check=False,
            capture_output=True,
            text=True,
            timeout=90,
        )
    except Exception as exc:
        return {
            "installed": False,
            "skipped": False,
            "reason": f"Could not run DecisionsAI Codex plugin installer: {exc}",
            "backend": status,
            "plugin": _codex_plugin_state(),
        }
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        return {
            "installed": False,
            "skipped": False,
            "reason": detail or "DecisionsAI Codex plugin installer failed.",
            "backend": status,
            "plugin": _codex_plugin_state(),
        }

    return {
        "installed": True,
        "skipped": False,
        "path": str(target),
        "marketplace": str(marketplace),
        "backend": status,
        "plugin": _codex_plugin_state(),
        "message": "DecisionsAI Codex plugin installed, cachebusted, and reinstalled through Codex.",
    }


def _install_local_cursor_plugin() -> dict:
    """Install the repo-local DecisionsAI Cursor plugin into Cursor's local plugin folder."""
    from distr.core.project_cli_backends import get_backend

    status = get_backend("cursor").setup_status().to_dict()
    if not _cursor_environment_available():
        return {
            "installed": False,
            "skipped": True,
            "reason": (
                "Cursor environment was not detected. Install Cursor first or run "
                "scripts/setup_project_clis.sh cursor, then retry plugin setup."
            ),
            "backend": status,
            "plugin": _cursor_plugin_state(),
        }

    from distr.core.plugins import CURSOR_PLUGIN_NAME, cursor_ide_source

    source = cursor_ide_source()
    manifest = source / ".cursor-plugin" / "plugin.json"
    if not manifest.exists():
        return {
            "installed": False,
            "skipped": True,
            "reason": "DecisionsAI Cursor plugin source was not found in this checkout.",
            "backend": status,
            "plugin": _cursor_plugin_state(),
        }

    cursor_home = Path(os.environ.get("CURSOR_HOME") or (Path.home() / ".cursor"))
    target = cursor_home / "plugins" / "local" / CURSOR_PLUGIN_NAME
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() or target.is_symlink():
        if target.is_symlink() or target.is_file():
            target.unlink()
        else:
            shutil.rmtree(target)
    shutil.copytree(
        source,
        target,
        ignore=shutil.ignore_patterns("__pycache__", ".DS_Store"),
    )

    return {
        "installed": True,
        "skipped": False,
        "path": str(target),
        "backend": status,
        "plugin": _cursor_plugin_state(),
        "message": "DecisionsAI Cursor plugin installed. Restart Cursor or run Developer: Reload Window.",
    }


def _codex_project_sync_payload(project) -> dict:
    from distr.core.project_cli_backends import get_backend

    folder = (project.folder_location or "").strip()
    folder_exists = bool(folder and Path(folder).expanduser().exists())
    plugin = _codex_plugin_state()
    try:
        backend_status = get_backend("codex").setup_status().to_dict()
    except Exception as exc:
        backend_status = {
            "id": "codex",
            "name": "Codex CLI",
            "ready": False,
            "state": "unavailable",
            "message": str(exc),
            "setup_required": True,
            "setup_instructions": "Install and authenticate Codex CLI, then make sure the codex command is on PATH.",
        }

    backend_ready = bool(backend_status.get("ready"))
    correlated = folder_exists and (backend_ready or plugin.get("available"))
    return {
        "project_id": project.id,
        "project_name": project.name or "",
        "project_folder": folder,
        "folder_exists": folder_exists,
        "current_backend": _backend_id_for_project(project),
        "recommended_backend": "codex",
        "correlated": correlated,
        "sync_ready": folder_exists and backend_ready,
        "plugin": plugin,
        "backend": backend_status,
        "message": (
            "Codex CLI is ready for this project."
            if folder_exists and backend_ready
            else "Project folder is missing."
            if not folder_exists
            else backend_status.get("message") or "Codex CLI needs setup."
        ),
    }


def _cursor_project_sync_payload(project) -> dict:
    from distr.core.project_cli_backends import get_backend

    folder = (project.folder_location or "").strip()
    folder_exists = bool(folder and Path(folder).expanduser().exists())
    plugin = _cursor_plugin_state()
    try:
        backend_status = get_backend("cursor").setup_status().to_dict()
    except Exception as exc:
        backend_status = {
            "id": "cursor",
            "name": "Cursor CLI",
            "ready": False,
            "state": "unavailable",
            "message": str(exc),
            "setup_required": True,
            "setup_instructions": "Install Cursor CLI support, then make sure cursor-agent is on PATH.",
        }

    backend_ready = bool(backend_status.get("ready"))
    correlated = folder_exists and (backend_ready or plugin.get("available"))
    return {
        "project_id": project.id,
        "project_name": project.name or "",
        "project_folder": folder,
        "folder_exists": folder_exists,
        "current_backend": _backend_id_for_project(project),
        "recommended_backend": "cursor",
        "correlated": correlated,
        "sync_ready": folder_exists and backend_ready,
        "plugin": plugin,
        "backend": backend_status,
        "message": (
            "Cursor CLI is ready for this project."
            if folder_exists and backend_ready
            else "Project folder is missing."
            if not folder_exists
            else backend_status.get("message") or "Cursor CLI needs setup."
        ),
    }





def register_routes(router, templates):
    from ..development.terminals import register_routes as register_terminal_routes
    register_terminal_routes(router, templates)

    @router.get("/projects")
    async def get_projects_list():
        """Get list of projects for the Projects page"""
        logger.info("GET /api/projects called")
        try:
            from sqlalchemy import desc
            from distr.core.db import get_session
            from distr.core.db.projects import Project
            from distr.core.kanban.scope import reconcile_active_scope
            with get_session() as session:
                # A project and its board are one scope; heal any legacy drift.
                reconcile_active_scope(session)
                projects = (
                    session.query(Project)
                    .filter(Project.deleted_at.is_(None))
                    .order_by(Project.position.asc(), desc(Project.modified_date), Project.id.asc())
                    .all()
                )
                return JSONResponse([
                    {
                        "id": p.id,
                        "name": p.name or "",
                        "description": p.description or "",
                        "folder_location": p.folder_location or "",
                        "in_use": bool(p.in_use),
                        "coding_backend": _backend_id_for_project(p),
                        "provider": p.provider or "",
                        "board_name": p.board_name or "",
                        "kanban_board_id": p.kanban_board_id,
                        "startup_instructions": p.startup_instructions or "",
                    }
                    for p in projects
                ])
        except Exception as e:
            logger.error(f"Failed to load projects: {e}", exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.post("/projects/{project_id}/open-folder")
    async def open_project_folder(project_id: int):
        """Open the linked project directory in the operating system file manager."""
        try:
            from distr.core.db import get_session
            from distr.core.db.projects import Project

            with get_session() as session:
                project = session.get(Project, project_id)
                if not project:
                    raise HTTPException(status_code=404, detail="Project not found")
                raw_folder = (project.folder_location or "").strip()
            if not raw_folder:
                raise HTTPException(status_code=404, detail="Project folder not found")
            folder = os.path.abspath(os.path.expanduser(raw_folder))
            if not os.path.isdir(folder):
                raise HTTPException(status_code=404, detail="Project folder not found")
            command, file_manager = _project_folder_open_command(folder)
            subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return JSONResponse({"success": True, "file_manager": file_manager})
        except HTTPException:
            raise
        except Exception as e:
            logger.error("Open project folder failed: %s", e, exc_info=True)
            raise HTTPException(status_code=500, detail=str(e))

    @router.post("/projects/reorder")
    async def reorder_projects(request: Request):
        """Persist manual Projects sidebar order. Expects {"order": [id1, id2, ...]}."""
        try:
            from sqlalchemy import desc
            from distr.core.db import get_session
            from distr.core.db.projects import Project

            body = await request.json()
            raw_order = body.get("order") if isinstance(body, dict) else None
            if not isinstance(raw_order, list):
                raise HTTPException(status_code=400, detail="order must be a list of project ids")

            ordered_ids: list[int] = []
            seen: set[int] = set()
            for raw_id in raw_order:
                try:
                    project_id = int(raw_id)
                except (TypeError, ValueError):
                    raise HTTPException(status_code=400, detail="order must contain project ids")
                if project_id > 0 and project_id not in seen:
                    ordered_ids.append(project_id)
                    seen.add(project_id)

            with get_session() as session:
                projects = (
                    session.query(Project)
                    .filter(Project.deleted_at.is_(None))
                    .order_by(Project.position.asc(), desc(Project.modified_date), Project.id.asc())
                    .all()
                )
                by_id = {project.id: project for project in projects}
                unknown = [project_id for project_id in ordered_ids if project_id not in by_id]
                if unknown:
                    raise HTTPException(status_code=400, detail="order contains unknown project ids")

                reordered = [by_id[project_id] for project_id in ordered_ids]
                remaining = [project for project in projects if project.id not in seen]
                for position, project in enumerate(reordered + remaining):
                    project.position = position
                session.commit()
                return JSONResponse({"success": True})
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to reorder projects: {e}", exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)


    @router.get("/projects/board-providers")
    async def get_board_providers():
        """Return board providers (Trello/Jira) that have at least one valid connected account."""
        try:
            from distr.core.settings import load_settings_from_db
            settings = load_settings_from_db()
            raw = settings.get("connected_accounts") or "[]"
            if isinstance(raw, str):
                try:
                    connected = json.loads(raw)
                except Exception:
                    connected = []
            else:
                connected = raw if isinstance(raw, list) else []
            trello_has = any(
                isinstance(a, dict) and a.get("provider") == "trello" and a.get("is_valid") and a.get("api_key") and a.get("api_token")
                for a in connected
            )
            jira_has = any(
                isinstance(a, dict) and a.get("provider") == "jira" and a.get("is_valid") and a.get("server_url") and a.get("email") and a.get("api_token")
                for a in connected
            )
            providers = [{"id": "trello", "name": "Trello"}] if trello_has else []
            if jira_has:
                providers.append({"id": "jira", "name": "Jira"})
            return JSONResponse({"providers": providers})
        except Exception as e:
            logger.error(f"Failed to get board providers: {e}", exc_info=True)
            return JSONResponse({"providers": []})

    @router.get("/projects/boards")
    async def get_boards(provider: Optional[str] = None):
        """Return boards for the given provider (trello or jira). Requires valid connected account(s)."""
        if provider not in ("trello", "jira"):
            return JSONResponse({"boards": []})
        try:
            from distr.core.settings import load_settings_from_db
            settings = load_settings_from_db()
            raw = settings.get("connected_accounts") or "[]"
            if isinstance(raw, str):
                try:
                    connected = json.loads(raw)
                except Exception:
                    connected = []
            else:
                connected = raw if isinstance(raw, list) else []
            if provider == "trello":
                from distr.core.integrations.trello_api import TrelloAPI
                accounts = [a for a in connected if isinstance(a, dict) and a.get("provider") == "trello" and a.get("is_valid") and a.get("api_key") and a.get("api_token")]
                all_boards = []
                for acc in accounts:
                    try:
                        api = TrelloAPI(acc.get("api_key", ""), acc.get("api_token", ""))
                        if api.test_connection():
                            for b in (api.get_boards() or []):
                                if not b.get("closed", False):
                                    all_boards.append({"id": b.get("id"), "name": b.get("name") or "Unnamed Board"})
                    except Exception as e:
                        logger.warning(f"Trello boards fetch: {e}")
                return JSONResponse({"boards": all_boards})
            else:
                import requests
                from base64 import b64encode
                accounts = [a for a in connected if isinstance(a, dict) and a.get("provider") == "jira" and a.get("is_valid") and a.get("server_url") and a.get("email") and a.get("api_token")]
                all_boards = []
                for acc in accounts:
                    try:
                        url = (acc.get("server_url") or "").strip()
                        if not url.startswith("http"):
                            url = "https://" + url
                        url = url.rstrip("/")
                        auth = b64encode(f"{acc.get('email')}:{acc.get('api_token')}".encode("ascii")).decode("ascii")
                        headers = {"Authorization": f"Basic {auth}", "Accept": "application/json"}
                        r = requests.get(f"{url}/rest/api/3/myself", headers=headers, timeout=10)
                        if r.status_code != 200:
                            continue
                        br = requests.get(f"{url}/rest/agile/1.0/board", headers=headers, params={"maxResults": 1000, "type": "scrum,kanban"}, timeout=30)
                        if br.status_code == 200 and "values" in br.json():
                            for b in br.json()["values"]:
                                location = b.get("location") or {}
                                all_boards.append({
                                    "id": str(b.get("id")),
                                    "name": b.get("name") or "Unnamed Board",
                                    "project_name": location.get("projectName") or "",
                                    "project_key": location.get("projectKey") or "",
                                })
                    except Exception as e:
                        logger.warning(f"Jira boards fetch: {e}")
                return JSONResponse({"boards": all_boards})
        except Exception as e:
            logger.error(f"Failed to get boards: {e}", exc_info=True)
            return JSONResponse({"boards": []})

    def _models_from_pi_json():
        from distr.core.project_cli_backends.models_catalog import models_from_pi_json
        return models_from_pi_json()

    def _model_entry(model_id: str, provider: str, name: str | None = None, **meta) -> dict:
        from distr.core.project_cli_backends.models_catalog import model_entry
        return model_entry(model_id, provider, name, **meta)

    def _dedupe_model_entries(models: list[dict]) -> list[dict]:
        from distr.core.project_cli_backends.models_catalog import dedupe_model_entries
        return dedupe_model_entries(models)

    def _settings_backed_cloud_models(settings: dict) -> list[dict]:
        from distr.core.project_cli_backends.models_catalog import settings_backed_cloud_models
        return settings_backed_cloud_models(settings)

    def _pi_cli_models(settings: dict | None = None) -> list[dict]:
        from distr.core.project_cli_backends.models_catalog import pi_cli_models
        return pi_cli_models(settings)

    def _opencode_models(settings: dict) -> tuple[list[dict], str, str]:
        from distr.core.project_cli_backends.models_catalog import opencode_models
        return opencode_models(settings)

    def _cli_model_metadata(models: list[dict], *, complexity: str = "medium") -> dict:
        from distr.core.project_cli_backends.catalog_probe import cli_model_metadata
        return cli_model_metadata(models, complexity=complexity)

    def _cursor_api_models(settings: dict) -> tuple[list[dict], str, str]:
        from distr.core.project_cli_backends.catalog_probe import cursor_api_models
        return cursor_api_models(settings)

    def _anthropic_models(settings: dict) -> tuple[list[dict], str, str]:
        from distr.core.project_cli_backends.catalog_probe import anthropic_models
        return anthropic_models(settings)

    def _codex_models(settings: dict) -> tuple[list[dict], str, str]:
        from distr.core.project_cli_backends.catalog_probe import codex_models
        return codex_models(settings)

    def _models_for_cli_backend(backend_id: str, settings: dict | None = None):
        from distr.core.project_cli_backends.catalog_probe import models_for_cli_backend
        return models_for_cli_backend(backend_id, settings)

    def _backend_truth(status_payload: dict | None, model_result: dict | None = None):
        from types import SimpleNamespace
        from distr.core.project_cli_backends.catalog_probe import backend_truth_contract

        return backend_truth_contract(SimpleNamespace(**(status_payload or {})), model_result or {})

    def _enrich_backend_rows(
        backends: list[dict],
        settings: dict | None = None,
        *,
        project_id: int | None = None,
        board_id: int | None = None,
    ) -> list[dict]:
        from distr.core.project_cli_backends import normalize_backend_id
        from distr.core.project_cli_backends.ide_handoff import is_ide_backend

        allowed_cli_backend_ids = {"pi", "cursor", "claude_code", "codex", "cline", "opencode"}
        settings = settings or {}
        rows: list[dict] = []
        for backend in backends or []:
            row = dict(backend or {})
            backend_id = normalize_backend_id(row.get("id"))
            if is_ide_backend(backend_id):
                continue
            if backend_id not in allowed_cli_backend_ids:
                continue
            ready = bool(row.get("ready")) and str(row.get("state") or "") != "auth_required"
            installed = bool(row.get("installed", ready))
            if not installed:
                health_state = "missing"
                health_message = row.get("message") or "Backend is not installed."
            elif not ready:
                health_state = "setup"
                health_message = row.get("message") or row.get("setup_instructions") or "Backend setup is incomplete."
            else:
                health_state = "ready"
                health_message = row.get("message") or "Backend is ready."
            connected = False
            running = False
            external_thread_id = ""
            live_meta = {}
            if project_id:
                try:
                    from distr.core.project_cli_backends.live_sessions import (
                        live_session_connected,
                        live_session_external_id,
                        live_session_is_alive,
                        snapshot_live_session_meta,
                    )

                    running = live_session_is_alive(project_id, backend_id, board_id=board_id)
                    connected = live_session_connected(project_id, backend_id, board_id=board_id)
                    external_thread_id = live_session_external_id(project_id, backend_id, board_id=board_id)
                    live_meta = snapshot_live_session_meta(project_id, backend_id, board_id=board_id)
                except Exception:
                    connected = False
                    running = False
                    external_thread_id = ""
                    live_meta = {}
            row["id"] = backend_id
            row["kind"] = "cli"
            row["supports_model_picker"] = True
            row["models_source"] = "runtime-snapshot"
            row["model_message"] = "Model catalog loads on demand."
            row["workflow_ready"] = ready
            row["health_state"] = health_state
            row["health_message"] = health_message
            row["catalog_verified"] = False
            row["model_catalog_state"] = "not_loaded"
            row["auth_verified"] = ready
            row["verified_model_count"] = 0
            row["connected"] = connected
            row["running"] = running
            row["external_thread_id"] = external_thread_id
            row["live_session"] = live_meta
            rows.append(row)
        kilo_ready = bool(settings.get("kilo_enabled") and (settings.get("kilo_key") or "").strip())
        rows.append({
            "id": "kilocode",
            "name": "Kilo",
            "kind": "provider",
            "installed": True,
            "ready": kilo_ready,
            "state": "ready" if kilo_ready else "setup",
            "message": "Kilo API is connected." if kilo_ready else "Connect the Kilo API in Third Party Vendors.",
            "supports_model_picker": True,
            "models_source": "kilo-api",
            "model_message": "Kilo models load from the connected API.",
            "workflow_ready": kilo_ready,
            "health_state": "ready" if kilo_ready else "setup",
            "health_message": "Kilo API is connected." if kilo_ready else "Connect the Kilo API in Third Party Vendors.",
            "catalog_verified": False,
            "model_catalog_state": "not_loaded",
            "auth_verified": kilo_ready,
            "verified_model_count": 0,
            "connected": False,
            "running": False,
            "external_thread_id": "",
            "live_session": {},
        })
        return rows

    def _project_backend_model(project_id: int | None, backend_id: str, fallback_model: str = ""):
        if project_id:
            try:
                from distr.core.db import get_session
                from distr.core.db.projects import Project

                with get_session() as session:
                    project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == project_id).first()
                    if project and (project.coding_backend_model or "").strip():
                        return (project.coding_backend_model or "").strip()
            except Exception:
                pass
        return fallback_model

    def _cli_setup_rows(settings: dict, active_backend: str = "") -> list[dict]:
        from distr.core.project_cli_backends import get_backend_statuses, normalize_backend_id
        from distr.gui.web.security import mask_secret

        statuses = {
            row.get("id"): row
            for row in get_backend_statuses(normalize_backend_id(active_backend) if active_backend else None).get("backends", [])
        }
        rows = [
            {
                "id": "pi",
                "name": "Pi",
                "credential_label": "Ollama URL",
                "credential_field": "ollama_url",
                "credential_type": "url",
                "enabled_field": "ollama_enabled",
                "enabled": bool(settings.get("ollama_enabled", True)),
                "key_set": bool((settings.get("ollama_url") or "").strip()),
                "masked": settings.get("ollama_url") or "http://localhost:11434/",
                "notes": "Local/free-first model runner. Models are scoped by Pi config and installed Ollama models.",
            },
            {
                "id": "cursor",
                "name": "Cursor CLI",
                "credential_label": "Cursor API key",
                "credential_field": "cursor_key",
                "credential_type": "secret",
                "credential_optional": True,
                "input_placeholder": "Paste optional Cursor API key",
                "enabled_field": "cursor_enabled",
                "enabled": bool(settings.get("cursor_enabled", False)),
                "key_set": bool((settings.get("cursor_key") or os.environ.get("CURSOR_API_KEY") or "").strip()),
                "masked": mask_secret(settings.get("cursor_key") or os.environ.get("CURSOR_API_KEY") or ""),
                "notes": "Use Cursor's CLI directly; authenticate with cursor-agent login or an optional API key.",
            },
            {
                "id": "codex",
                "name": "Codex CLI",
                "credential_label": "OpenAI API key",
                "credential_field": "openai_key",
                "credential_type": "secret",
                "credential_optional": True,
                "input_placeholder": "Paste optional OpenAI API key",
                "enabled_field": "openai_enabled",
                "enabled": bool(settings.get("openai_enabled", False)),
                "key_set": bool((settings.get("openai_key") or os.environ.get("OPENAI_API_KEY") or "").strip()),
                "masked": mask_secret(settings.get("openai_key") or os.environ.get("OPENAI_API_KEY") or ""),
                "notes": "Use Codex CLI for implementation steps; authenticate with codex login or an optional OpenAI API key.",
            },
            {
                "id": "claude_code",
                "name": "Claude Code",
                "credential_label": "Anthropic API key",
                "credential_field": "anthropic_key",
                "credential_type": "secret",
                "credential_optional": True,
                "input_placeholder": "Paste optional Anthropic API key",
                "enabled_field": "anthropic_enabled",
                "enabled": bool(settings.get("anthropic_enabled", False)),
                "key_set": bool((settings.get("anthropic_key") or os.environ.get("ANTHROPIC_API_KEY") or "").strip()),
                "masked": mask_secret(settings.get("anthropic_key") or os.environ.get("ANTHROPIC_API_KEY") or ""),
                "notes": "Claude Code supports aliases such as Sonnet, Opus, and Haiku; authenticate with claude login or an optional Anthropic API key.",
            },
            {
                "id": "openrouter",
                "name": "OpenRouter",
                "credential_label": "OpenRouter API key",
                "credential_field": "openrouter_key",
                "credential_type": "secret",
                "input_placeholder": "Paste OpenRouter API key",
                "enabled_field": "openrouter_enabled",
                "enabled": bool(settings.get("openrouter_enabled", False)),
                "key_set": bool((settings.get("openrouter_key") or "").strip()),
                "masked": mask_secret(settings.get("openrouter_key") or ""),
                "notes": "Cloud provider used by Pi/OpenCode routed models.",
            },
            {
                "id": "groq",
                "name": "Groq",
                "credential_label": "Groq API key",
                "credential_field": "groq_key",
                "credential_type": "secret",
                "input_placeholder": "Paste Groq API key",
                "enabled_field": "groq_enabled",
                "enabled": bool(settings.get("groq_enabled", False)),
                "key_set": bool((settings.get("groq_key") or "").strip()),
                "masked": mask_secret(settings.get("groq_key") or ""),
                "notes": "Cloud provider used by Pi/OpenCode routed models.",
            },
            {
                "id": "kilocode",
                "name": "Kilo",
                "credential_label": "Kilo API key",
                "credential_field": "kilo_key",
                "credential_type": "secret",
                "input_placeholder": "Paste Kilo API key",
                "enabled_field": "kilo_enabled",
                "enabled": bool(settings.get("kilo_enabled", False)),
                "key_set": bool((settings.get("kilo_key") or "").strip()),
                "masked": mask_secret(settings.get("kilo_key") or ""),
                "notes": "Cloud provider used by Pi/OpenCode routed models.",
            },
            {
                "id": "gemini",
                "name": "Google Gemini",
                "credential_label": "Gemini API key",
                "credential_field": "gemini_key",
                "credential_type": "secret",
                "input_placeholder": "Paste Gemini API key",
                "enabled_field": "gemini_enabled",
                "enabled": bool(settings.get("gemini_enabled", False)),
                "key_set": bool((settings.get("gemini_key") or "").strip()),
                "masked": mask_secret(settings.get("gemini_key") or ""),
                "notes": "Cloud provider used by Pi/OpenCode routed models.",
            },
            {
                "id": "nvidia",
                "name": "NVIDIA",
                "credential_label": "NVIDIA API key",
                "credential_field": "nvidia_key",
                "credential_type": "secret",
                "input_placeholder": "Paste NVIDIA API key",
                "enabled_field": "nvidia_enabled",
                "enabled": bool(settings.get("nvidia_enabled", False)),
                "key_set": bool((settings.get("nvidia_key") or "").strip()),
                "masked": mask_secret(settings.get("nvidia_key") or ""),
                "notes": "Cloud provider used by Pi/OpenCode routed models.",
            },
        ]
        for row in rows:
            status = statuses.get(row["id"]) or {}
            model_result = _models_for_cli_backend(row["id"], settings)
            model_meta = _cli_model_metadata(model_result.get("models") or [])
            row["status"] = status
            row["ready"] = bool(status.get("ready"))
            row["state"] = status.get("state") or ("ready" if row["ready"] else "not_ready")
            row["message"] = status.get("message") or ""
            row["model_summary"] = model_meta["summary"]
            row["recommended_model"] = model_meta["recommended_model"]
            row["models_source"] = model_result.get("source") or ""
            row["model_message"] = model_result.get("message") or ""
            row.update(_backend_truth(status, model_result))
        return rows

    @router.get("/projects/cli-setup")
    async def get_cli_setup(request: Request):
        """Return CLI credential/setup state plus backend readiness."""
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db()
        return JSONResponse({
            "success": True,
            "active_backend": request.query_params.get("backend_id") or "",
            "clis": _cli_setup_rows(settings, request.query_params.get("backend_id") or ""),
        })

    @router.get("/projects/harness-doctor")
    async def get_harness_doctor():
        """Return read-only harness pack, projection, and CLI setup health."""
        from distr.core.harness_doctor import assess_harness_stack

        return JSONResponse({"success": True, "report": assess_harness_stack()})

    @router.post("/projects/cli-setup")
    async def save_cli_setup(request: Request):
        """Save one CLI setup row. Blank secret values keep the existing secret."""
        body = await request.json()
        cli_id = (body.get("id") or "").strip().lower()
        enabled = bool(body.get("enabled", True))
        value = (body.get("value") or "").strip()
        field_map = {
            "pi": ("ollama_enabled", "ollama_url", "http://localhost:11434/"),
            "cursor": ("cursor_enabled", "cursor_key", ""),
            "codex": ("openai_enabled", "openai_key", ""),
            "claude_code": ("anthropic_enabled", "anthropic_key", ""),
            "openrouter": ("openrouter_enabled", "openrouter_key", ""),
            "groq": ("groq_enabled", "groq_key", ""),
            "kilocode": ("kilo_enabled", "kilo_key", ""),
            "gemini": ("gemini_enabled", "gemini_key", ""),
            "nvidia": ("nvidia_enabled", "nvidia_key", ""),
        }
        if cli_id not in field_map:
            return JSONResponse({"success": False, "error": "Unsupported CLI"}, status_code=400)

        from distr.core.settings import load_settings_from_db
        from distr.core.utils import save_settings_to_db
        from ._shared import resolve_secret_update

        enabled_field, value_field, default_value = field_map[cli_id]
        settings = load_settings_from_db()
        update = {enabled_field: enabled}
        if value_field == "ollama_url":
            update[value_field] = value or settings.get(value_field) or default_value
        else:
            update[value_field] = resolve_secret_update(settings.get(value_field) or "", value)
        save_settings_to_db(update)
        updated = load_settings_from_db()
        return JSONResponse({
            "success": True,
            "cli": next((row for row in _cli_setup_rows(updated, cli_id) if row["id"] == cli_id), None),
        })

    @router.post("/projects/cli-setup/{backend_id}/test")
    async def test_cli_setup(backend_id: str):
        """Check backend readiness and return the current model catalog."""
        from distr.core.project_cli_backends import get_backend, normalize_backend_id
        from distr.core.settings import load_settings_from_db

        normalized = normalize_backend_id(backend_id)
        settings = load_settings_from_db()
        status = get_backend(normalized).setup_status().to_dict()
        model_result = _models_for_cli_backend(normalized, settings)
        model_meta = _cli_model_metadata(model_result.get("models") or [])
        truth = _backend_truth(status, model_result)
        return JSONResponse({
            "success": bool(truth.get("workflow_ready")),
            "backend_id": normalized,
            "status": status,
            "models": model_result.get("models") or [],
            "model_summary": model_meta["summary"],
            "recommended_model": model_meta["recommended_model"],
            "source": model_result.get("source") or "",
            "message": model_result.get("message") or status.get("message") or "",
            "truth": truth,
        })

    @router.get("/projects/cli-models")
    async def get_cli_models(request: Request):
        """Return available models for the selected project CLI backend."""
        from distr.core.project_cli_backends import normalize_backend_id, normalize_route_backend_id

        route_backend_id = normalize_route_backend_id(request.query_params.get("backend_id"))
        backend_id = "pi" if route_backend_id == "kilocode" else normalize_backend_id(route_backend_id)
        try:
            project_id = int(request.query_params.get("project_id") or "0") or None
        except Exception:
            project_id = None
        from distr.core.settings import load_settings_from_db

        def _load_payload():
            settings = load_settings_from_db()
            try:
                if route_backend_id == "kilocode":
                    models = [
                        row for row in _pi_cli_models(settings)
                        if str(row.get("provider") or "").lower() == "kilocode"
                    ]
                    model_result = {
                        "models": models,
                        "source": "kilo-api",
                        "message": "" if models else "Connect the Kilo API in Third Party Vendors.",
                        "kind": "provider",
                        "supports_model_picker": True,
                    }
                else:
                    model_result = _models_for_cli_backend(backend_id, settings)
                    models = model_result.get("models") or []
            except Exception as exc:
                logger.exception("cli-models failed for backend=%s", backend_id)
                model_result = {"models": [], "source": "error", "message": str(exc)}
                models = []
            model_meta = _cli_model_metadata(models)
            from distr.core.project_cli_backends.ide_handoff import is_ide_backend

            # Get current Pi model from settings as the legacy/global fallback.
            try:
                from distr.core.db import get_session as db_session
                with db_session() as session:
                    from sqlalchemy import text
                    row = session.execute(text("SELECT coding_llm_provider, coding_llm_model FROM settings LIMIT 1")).first()
                    current_provider = (row[0] or "ollama") if row else "ollama"
                    current_model = (row[1] or "") if row else ""
            except Exception:
                current_provider = "ollama"
                current_model = ""
            if backend_id != "pi":
                current_provider = backend_id
            current_model = _project_backend_model(project_id, backend_id, current_model if backend_id == "pi" else "")
            if route_backend_id == "kilocode":
                current_provider = "kilocode"
                current_model = ""
            if is_ide_backend(backend_id):
                current_model = ""
                current_provider = backend_id
            elif not current_model:
                current_model = "auto" if backend_id in ("cursor", "codex", "cline", "opencode") else ("default" if backend_id == "claude_code" else "")
                current_provider = "kilocode" if route_backend_id == "kilocode" else backend_id

            return {
                "backend_id": route_backend_id,
                "models": models,
                "model_summary": model_meta["summary"],
                "recommended_model": model_meta["recommended_model"],
                "source": model_result.get("source") or "",
                "message": model_result.get("message") or "",
                "current_provider": current_provider,
                "current_model": current_model,
                "backend_kind": model_result.get("kind") or "cli",
                "supports_model_picker": bool(model_result.get("supports_model_picker", True)),
                "truth": _backend_truth({"installed": True, "ready": True, "state": "ready", "message": ""}, model_result),
            }

        return JSONResponse(await asyncio.to_thread(_load_payload))

    @router.get("/projects/{project_id}/cli/preflight")
    async def get_cli_preflight(project_id: int, probe: bool = True):
        """Pre-flight Pi + coding model before starting the project CLI agent."""
        from distr.core.pi_preflight import preflight_pi_coding_cli

        try:
            from distr.core.db import get_session as db_session
            from distr.core.db.projects import Project

            with db_session() as session:
                project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == project_id).first()
                if not project:
                    return JSONResponse({"ok": False, "user_message": "Project not found"}, status_code=404)
                cwd = (project.folder_location or "").strip() or os.path.expanduser("~")
        except Exception as e:
            return JSONResponse({"ok": False, "user_message": str(e)}, status_code=500)

        pf = preflight_pi_coding_cli(project_id=project_id, cwd=cwd, probe_model=bool(probe))
        return JSONResponse(pf.to_dict())

    @router.post("/projects/cli-model")
    async def set_cli_model(request: Request):
        """Set the CLI model and restart active pi RPC sessions with the new model."""
        body = await request.json()
        from distr.core.project_cli_backends import normalize_backend_id

        model = (body.get("model") or "").strip()
        provider = (body.get("provider") or "").strip()
        backend_id = normalize_backend_id(body.get("backend_id"))
        project_id = body.get("project_id")
        if not model:
            return JSONResponse({"success": False, "error": "model required"}, status_code=400)

        if backend_id == "pi":
            from distr.core.pi_preflight import preflight_pi_coding_cli

            pf = preflight_pi_coding_cli(
                project_id=int(project_id) if project_id else None,
                provider=provider or "ollama",
                model=model,
                probe_model=True,
            )
            if not pf.ok:
                return JSONResponse(
                    {
                        "success": False,
                        "error": pf.user_message,
                        "preflight": pf.to_dict(),
                    },
                    status_code=400,
                )

        try:
            from distr.core.db import get_session as db_session
            with db_session() as session:
                from sqlalchemy import text
                if project_id:
                    from distr.core.db.projects import Project
                    project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == int(project_id)).first()
                    if project:
                        project.coding_backend_model = model
                if backend_id == "pi":
                    session.execute(text("UPDATE settings SET coding_llm_model = :m, coding_llm_provider = :p"), {"m": model, "p": provider or "ollama"})
                session.commit()
            logger.info(f"CLI model set to: {backend_id}/{provider}/{model}")
            
            # Mark active RPC sessions as stale so they restart on next prompt
            # (don't kill all sessions — they'll lazily restart with new model)
            if backend_id == "pi":
                from distr.core.pi_rpc import _rpc_sessions
                for pid, rpc in list(_rpc_sessions.items()):
                    if project_id and int(pid) != int(project_id):
                        continue
                    rpc._provider = provider or "ollama"
                    rpc._model = model
                    # If there's a running pi, kill it so next prompt spawns with new model
                    if rpc.is_alive:
                        rpc._running = False
                        try:
                            rpc._process.terminate()
                        except Exception:
                            pass
            
            return JSONResponse({"success": True, "model": model, "provider": provider, "backend_id": backend_id})
        except Exception as e:
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)

    # harnesssrc 2026-10-22: one source for every harness dropdown (installed only, binary detection).
    @router.get("/harnesses/installed")
    async def get_installed_harnesses(all: bool = False):
        from distr.core.project_cli_backends.installed import detect_harnesses

        rows = await asyncio.to_thread(detect_harnesses)
        return JSONResponse({
            "harnesses": [r for r in rows if r["installed"]] if not all else rows,
            "source": "binary_detection",
        })

    @router.get("/projects/cli-backends")
    async def get_cli_backends():
        """Return all supported project coding CLI backends and setup state."""
        from distr.core.project_cli_backends import get_backend_statuses
        from distr.core.settings import load_settings_from_db

        def _load_payload():
            payload = get_backend_statuses()
            payload["backends"] = _enrich_backend_rows(payload.get("backends") or [], load_settings_from_db())
            return payload

        payload = await asyncio.to_thread(_load_payload)
        return JSONResponse(payload)

    @router.get("/projects/{project_id}/cli-backends")
    async def get_project_cli_backends(project_id: int, board_id: Optional[int] = None):
        """Return supported project coding CLI backends for a specific project."""
        from distr.core.db import get_session
        from distr.core.db.projects import Project
        from distr.core.project_cli_backends import get_backend_statuses
        from distr.core.settings import load_settings_from_db

        def _load_payload():
            with get_session() as session:
                project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == project_id).first()
                if not project:
                    raise HTTPException(status_code=404, detail="Project not found")
                payload = get_backend_statuses(_backend_id_for_project(project))
                payload["backends"] = _enrich_backend_rows(
                    payload.get("backends") or [],
                    load_settings_from_db(),
                    project_id=project_id,
                    board_id=board_id,
                )
                return payload

        return JSONResponse(await asyncio.to_thread(_load_payload))

    @router.post("/projects/{project_id}/cli-backends/{backend_id}/setup")
    async def setup_project_cli_backend(project_id: int, backend_id: str):
        """Run or describe setup for a project coding CLI backend."""
        from distr.core.db import get_session
        from distr.core.db.projects import Project
        from distr.core.project_cli_backends import get_backend, normalize_backend_id

        with get_session() as session:
            project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == project_id).first()
            if not project:
                raise HTTPException(status_code=404, detail="Project not found")

        normalized_backend_id = normalize_backend_id(backend_id)
        if normalized_backend_id == "codex":
            try:
                install = _install_local_codex_plugin()
            except Exception as exc:
                logger.exception("Codex plugin setup failed")
                install = {"installed": False, "error": str(exc)}
            payload = install.get("backend") or get_backend("codex").setup_status().to_dict()
            payload.update({
                "plugin_install": install,
                "message": (
                    "Codex CLI is available and the DecisionsAI Codex plugin was installed."
                    if install.get("installed")
                    else install.get("reason") or install.get("error") or payload.get("message") or "Codex setup checked."
                ),
            })
            return JSONResponse(payload)
        if normalized_backend_id == "cursor":
            try:
                install = _install_local_cursor_plugin()
            except Exception as exc:
                logger.exception("Cursor plugin setup failed")
                install = {"installed": False, "error": str(exc)}
            payload = install.get("backend") or get_backend("cursor").setup_status().to_dict()
            payload.update({
                "plugin_install": install,
                "message": (
                    "Cursor CLI is available and the DecisionsAI Cursor plugin was installed."
                    if install.get("installed")
                    else install.get("reason") or install.get("error") or payload.get("message") or "Cursor setup checked."
                ),
            })
            return JSONResponse(payload)

        backend = get_backend(normalized_backend_id)
        status = await backend.install_or_setup()
        return JSONResponse(status.to_dict())

    @router.put("/projects/{project_id}/coding-backend")
    async def set_project_coding_backend(project_id: int, request: Request):
        """Persist the active coding CLI backend for a project."""
        body = await request.json()
        from distr.core.db import get_session
        from distr.core.db.projects import Project
        from distr.core.project_cli_backends import get_backend_statuses, normalize_backend_id

        backend_id = normalize_backend_id(body.get("coding_backend") or body.get("backend_id"))

        with get_session() as session:
            project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == project_id).first()
            if not project:
                raise HTTPException(status_code=404, detail="Project not found")
            project.coding_backend = backend_id
            project.coding_backend_model = ""
            session.commit()
        payload = {"success": True, **get_backend_statuses(backend_id)}
        return JSONResponse(payload)

    @router.get("/projects/{project_id}/codex-sync")
    async def get_project_codex_sync(project_id: int):
        """Report whether this Decisions project can be correlated with Codex."""
        from distr.core.db import get_session
        from distr.core.db.projects import Project

        with get_session() as session:
            project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == project_id).first()
            if not project:
                raise HTTPException(status_code=404, detail="Project not found")
            return JSONResponse(_codex_project_sync_payload(project))

    @router.post("/projects/{project_id}/codex-sync")
    async def sync_project_to_codex(project_id: int):
        """Bind this project to the Codex CLI backend when the user requests it."""
        from distr.core.db import get_session
        from distr.core.db.projects import Project
        from distr.core.project_cli_backends import get_backend_statuses

        plugin_install = _install_local_codex_plugin()
        with get_session() as session:
            project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == project_id).first()
            if not project:
                raise HTTPException(status_code=404, detail="Project not found")
            project.coding_backend = "codex"
            if not (project.coding_backend_model or "").strip():
                project.coding_backend_model = "auto"
            session.commit()
            payload = _codex_project_sync_payload(project)
        return JSONResponse({
            "success": True,
            "plugin_install": plugin_install,
            **payload,
            **get_backend_statuses("codex"),
        })

    @router.get("/projects/{project_id}/cursor-sync")
    async def get_project_cursor_sync(project_id: int):
        """Report whether this Decisions project can be correlated with Cursor."""
        from distr.core.db import get_session
        from distr.core.db.projects import Project

        with get_session() as session:
            project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == project_id).first()
            if not project:
                raise HTTPException(status_code=404, detail="Project not found")
            return JSONResponse(_cursor_project_sync_payload(project))

    @router.post("/projects/{project_id}/cursor-sync")
    async def sync_project_to_cursor(project_id: int):
        """Bind this project to the Cursor CLI backend and install the Cursor plugin."""
        from distr.core.db import get_session
        from distr.core.db.projects import Project
        from distr.core.project_cli_backends import get_backend_statuses

        plugin_install = _install_local_cursor_plugin()
        with get_session() as session:
            project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == project_id).first()
            if not project:
                raise HTTPException(status_code=404, detail="Project not found")
            project.coding_backend = "cursor"
            if not (project.coding_backend_model or "").strip():
                project.coding_backend_model = "auto"
            session.commit()
            payload = _cursor_project_sync_payload(project)
        return JSONResponse({
            "success": True,
            "plugin_install": plugin_install,
            **payload,
            **get_backend_statuses("cursor"),
        })

    @router.get("/projects/{project_id}/orchestration-activity")
    async def get_project_orchestration_activity(project_id: int, event_limit: int = 50, rule_limit: int = 20):
        """Return recent orchestration activity for a project."""
        from distr.core.db import get_session
        from distr.core.db.projects import Project

        with get_session() as session:
            project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == project_id).first()
            if not project:
                raise HTTPException(status_code=404, detail="Project not found")
        try:
            from distr.core.orchestrator import list_project_activity
            from distr.gui.web.pagination import clamp_limit

            return JSONResponse(
                list_project_activity(
                    project_id,
                    event_limit=clamp_limit(event_limit, default=50),
                    rule_limit=clamp_limit(rule_limit, default=20),
                )
            )
        except Exception as e:
            logger.error("Project orchestration activity failed: %s", e, exc_info=True)
            raise HTTPException(status_code=500, detail=str(e))

    @router.get("/projects/{project_id}")
    async def get_project_detail(project_id: int):
        """Get full project details including context items and files (matches desktop Projects UI)."""
        try:
            from distr.core.db import get_session
            from distr.core.db.projects import Project, ProjectContextItem, ProjectFile
            with get_session() as session:
                project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == project_id).first()
                if not project:
                    raise HTTPException(status_code=404, detail="Project not found")
                context_items = session.query(ProjectContextItem).filter(ProjectContextItem.project_id == project_id).order_by(ProjectContextItem.modified_date.desc()).all()
                files = session.query(ProjectFile).filter(ProjectFile.project_id == project_id).order_by(ProjectFile.modified_date.desc()).all()
                return JSONResponse({
                    "id": project.id,
                    "name": project.name or "",
                    "description": project.description or "",
                    "notes": project.notes or "",
                    "folder_location": project.folder_location or "",
                    "in_use": bool(project.in_use),
                    "provider": project.provider or "",
                    "coding_backend": _backend_id_for_project(project),
                    "coding_backend_model": project.coding_backend_model or "",
                    "board_id": project.board_id or "",
                    "board_name": project.board_name or "",
                    "kanban_board_id": project.kanban_board_id,
                    "additional_trigger_words": project.additional_trigger_words or "[]",
                    "startup_instructions": project.startup_instructions or "",
                    "start_time_tracker": bool(getattr(project, "start_time_tracker", True)),
                    "agent_ignored": bool(getattr(project, "agent_ignored", False)),
                    "context_items": [{"id": c.id, "title": c.title or "", "content": c.content or ""} for c in context_items],
                    "files": [{"id": f.id, "filename": f.filename or "", "description": f.description or "", "file_path": f.file_path or ""} for f in files],
                })
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to load project detail: {e}", exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.post("/projects/{project_id}/context-items")
    async def create_context_item(project_id: int, payload: ContextItemCreate):
        """Add a context item to a project (matches desktop Add Context Item)."""
        try:
            from distr.core.db import get_session
            from distr.core.db.projects import Project, ProjectContextItem
            with get_session() as session:
                project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == project_id).first()
                if not project:
                    raise HTTPException(status_code=404, detail="Project not found")
                title = (payload.title or "").strip()
                content = (payload.content or "").strip()
                if not title:
                    raise HTTPException(status_code=400, detail="Title is required")
                if not content:
                    raise HTTPException(status_code=400, detail="Content is required")
                item = ProjectContextItem(project_id=project_id, title=title, content=content)
                session.add(item)
                session.commit()
                session.refresh(item)
                try:
                    from distr.core.workspace_memory.lifecycle import hook_ensure_workspace

                    hook_ensure_workspace("projects", project_id, reason="create_context_item")
                except Exception:
                    pass
                return JSONResponse({"id": item.id, "success": True})
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to create context item: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=str(e))

    @router.put("/projects/{project_id}/context-items/{item_id}")
    async def update_context_item(project_id: int, item_id: int, payload: ContextItemUpdate):
        """Update a project context item (matches desktop Edit Context Item)."""
        try:
            from distr.core.db import get_session
            from distr.core.db.projects import ProjectContextItem
            with get_session() as session:
                item = session.query(ProjectContextItem).filter(
                    ProjectContextItem.id == item_id,
                    ProjectContextItem.project_id == project_id
                ).first()
                if not item:
                    raise HTTPException(status_code=404, detail="Context item not found")
                if payload.title is not None:
                    item.title = (payload.title or "").strip()
                if payload.content is not None:
                    item.content = (payload.content or "").strip()
                session.commit()
                try:
                    from distr.core.workspace_memory.lifecycle import hook_ensure_workspace

                    hook_ensure_workspace("projects", project_id, reason="update_context_item")
                except Exception:
                    pass
                return JSONResponse({"success": True})
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to update context item: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=str(e))

    @router.delete("/projects/{project_id}/context-items/{item_id}")
    async def delete_context_item(project_id: int, item_id: int):
        """Remove a project context item (matches desktop Remove Context Item)."""
        try:
            from distr.core.db import get_session
            from distr.core.db.projects import ProjectContextItem
            with get_session() as session:
                item = session.query(ProjectContextItem).filter(
                    ProjectContextItem.id == item_id,
                    ProjectContextItem.project_id == project_id
                ).first()
                if not item:
                    raise HTTPException(status_code=404, detail="Context item not found")
                session.delete(item)
                session.commit()
                try:
                    from distr.core.workspace_memory.lifecycle import hook_ensure_workspace

                    hook_ensure_workspace("projects", project_id, reason="delete_context_item")
                except Exception:
                    pass
                return JSONResponse({"success": True})
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to delete context item: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=str(e))

    def _safe_filename(name: str) -> str:
        """Sanitize filename: strip path, allow alphanumeric, dash, underscore, dot."""
        base = os.path.basename(name) if name else "file"
        base = re.sub(r"[^\w\-.]", "_", base)
        return base or "file"

    @router.post("/projects/{project_id}/files")
    async def upload_project_file(project_id: int, file: UploadFile = File(...), description: Optional[str] = Form(None)):
        """Upload a file for a project; file is stored under PROJECT_UPLOADS_DIR and a ProjectFile record is created."""
        try:
            from distr.core.db import get_session
            from distr.core.db.projects import Project, ProjectFile
            if not file.filename:
                raise HTTPException(status_code=400, detail="No file selected")
            with get_session() as session:
                project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == project_id).first()
                if not project:
                    raise HTTPException(status_code=404, detail="Project not found")
            project_dir = os.path.join(PROJECT_UPLOADS_DIR, str(project_id))
            os.makedirs(project_dir, exist_ok=True)
            base_name = _safe_filename(file.filename)
            stem, ext = os.path.splitext(base_name)
            dest_name = base_name
            dest_path = os.path.join(project_dir, dest_name)
            n = 0
            while os.path.exists(dest_path):
                n += 1
                dest_name = f"{stem}_{n}{ext}"
                dest_path = os.path.join(project_dir, dest_name)
            contents = await file.read()
            with open(dest_path, "wb") as f:
                f.write(contents)
            with get_session() as session:
                pf = ProjectFile(project_id=project_id, filename=dest_name, description=(description or "").strip() or None, file_path=os.path.abspath(dest_path))
                session.add(pf)
                session.commit()
                session.refresh(pf)
                out_id = pf.id
                out_filename = pf.filename
            return JSONResponse({"id": out_id, "filename": out_filename, "success": True})
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to upload project file: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=str(e))

    @router.post("/projects/{project_id}/files/{file_id}/open-folder")
    async def open_project_file_folder(project_id: int, file_id: int):
        """Open the file's folder in the system file manager (Finder on macOS)."""
        try:
            from distr.core.db import get_session
            from distr.core.db.projects import ProjectFile
            with get_session() as session:
                pf = session.query(ProjectFile).filter(ProjectFile.id == file_id, ProjectFile.project_id == project_id).first()
                if not pf:
                    raise HTTPException(status_code=404, detail="File not found")
                path = (pf.file_path or "").strip()
            if not path or not os.path.isfile(path):
                raise HTTPException(status_code=404, detail="File not found on disk")
            folder = os.path.dirname(path)
            if sys.platform == "darwin":
                subprocess.run(["open", "-R", path], check=False, timeout=5)
            elif sys.platform == "win32":
                subprocess.run(["explorer", "/select," + path], check=False, timeout=5)
            else:
                subprocess.run(["xdg-open", folder], check=False, timeout=5)
            return JSONResponse({"success": True})
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Open file folder failed: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=str(e))

    @router.delete("/projects/{project_id}/files/{file_id}")
    async def delete_project_file(project_id: int, file_id: int):
        """Remove a project file and delete the file from disk if under PROJECT_UPLOADS_DIR."""
        try:
            from distr.core.db import get_session
            from distr.core.db.projects import ProjectFile
            with get_session() as session:
                pf = session.query(ProjectFile).filter(ProjectFile.id == file_id, ProjectFile.project_id == project_id).first()
                if not pf:
                    raise HTTPException(status_code=404, detail="File not found")
                path = (pf.file_path or "").strip()
                session.delete(pf)
                session.commit()
            if path and os.path.isabs(path) and path.startswith(os.path.abspath(PROJECT_UPLOADS_DIR)) and os.path.isfile(path):
                try:
                    os.remove(path)
                except OSError as e:
                    logger.warning(f"Could not remove uploaded file {path}: {e}")
            return JSONResponse({"success": True})
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to delete project file: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=str(e))

    @router.get("/browse-folder")
    async def browse_folder(initial_dir: Optional[str] = None):
        """Open native folder picker and return selected path (matches desktop Browse folder).
        On macOS uses osascript so no Python dock icon or focus steal; on Windows/Linux uses tkinter."""
        try:
            initial = (initial_dir or "").strip() or os.path.expanduser("~")
            if not os.path.isdir(initial):
                initial = os.path.expanduser("~")
            path = ""
            if sys.platform == "darwin":
                # macOS: osascript shows native folder picker without spawning Python (no dock icon)
                esc = initial.replace("\\", "\\\\").replace('"', '\\"')
                script = (
                    f'return POSIX path of (choose folder with prompt "Select project folder" '
                    f'default location (POSIX file "{esc}"))'
                )
                result = subprocess.run(
                    ["osascript", "-e", script],
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                path = (result.stdout or "").strip()
                if result.returncode != 0 and "User canceled" not in (result.stderr or ""):
                    logger.warning(f"osascript browse-folder: {result.stderr}")
            else:
                # Windows/Linux: tkinter (Python subprocess may show in taskbar/dock)
                env = os.environ.copy()
                env["BROWSE_INITIAL_DIR"] = initial
                code = (
                    "import os\n"
                    "import tkinter\n"
                    "from tkinter import filedialog\n"
                    "root = tkinter.Tk()\n"
                    "root.withdraw()\n"
                    "root.attributes('-topmost', True)\n"
                    "path = filedialog.askdirectory(initialdir=os.environ.get('BROWSE_INITIAL_DIR', ''), title='Select project folder')\n"
                    "print(path or '')\n"
                )
                result = subprocess.run(
                    [sys.executable, "-c", code],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
                path = (result.stdout or "").strip()
            if path:
                return JSONResponse({"path": path})
            return JSONResponse({"error": "No folder selected"})
        except subprocess.TimeoutExpired:
            return JSONResponse({"error": "Folder selection timed out"})
        except Exception as e:
            logger.error(f"Browse folder failed: {e}", exc_info=True)
            return JSONResponse({"error": str(e)})

    @router.put("/projects/{project_id}")
    async def update_project(project_id: int, payload: ProjectUpdate):
        """Update a project by id"""
        try:
            from distr.core.db import get_session
            from distr.core.db.projects import Project
            with get_session() as session:
                project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == project_id).first()
                if not project:
                    raise HTTPException(status_code=404, detail="Project not found")
                if payload.name is not None:
                    project.name = payload.name
                if payload.description is not None:
                    project.description = payload.description
                if payload.notes is not None:
                    project.notes = payload.notes
                if payload.folder_location is not None:
                    project.folder_location = payload.folder_location
                if payload.additional_trigger_words is not None:
                    project.additional_trigger_words = payload.additional_trigger_words
                if payload.startup_instructions is not None:
                    project.startup_instructions = payload.startup_instructions
                if payload.start_time_tracker is not None:
                    project.start_time_tracker = bool(payload.start_time_tracker)
                if getattr(payload, "agent_ignored", None) is not None:
                    project.agent_ignored = bool(payload.agent_ignored)
                if payload.coding_backend is not None:
                    from distr.core.project_cli_backends import normalize_backend_id

                    project.coding_backend = normalize_backend_id(payload.coding_backend)
                if payload.coding_backend_model is not None:
                    project.coding_backend_model = (payload.coding_backend_model or "").strip()
                fields_set = getattr(payload, "model_fields_set", getattr(payload, "__fields_set__", set()))
                if "provider" in fields_set:
                    project.provider = payload.provider
                if "board_id" in fields_set:
                    project.board_id = payload.board_id
                if "board_name" in fields_set:
                    project.board_name = payload.board_name
                if "kanban_board_id" in fields_set:
                    project.kanban_board_id = payload.kanban_board_id or None
                session.commit()
                try:
                    from distr.core.workspace_memory.lifecycle import hook_ensure_workspace
                    from distr.core.workspace_memory.sync import sync_projection_for_project

                    hook_ensure_workspace("projects", project_id, reason="update_project")
                    if project.folder_location:
                        sync_projection_for_project(project_id)
                except Exception:
                    logger.debug("update_project: workspace sync failed", exc_info=True)
                from distr.core.tensology_project_sync import invalidate_project_sync
                invalidate_project_sync()
                return JSONResponse({"success": True})
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to update project: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=str(e))

    @router.post("/projects/{project_id}/use")
    async def set_project_in_use(project_id: int):
        """Set this project as the one in use (only one can be in use).
        Also sets the linked kanban board as in_use if one exists."""
        try:
            from distr.core.db import get_session
            from distr.core.db.projects import Project
            from distr.core.kanban.scope import set_active_project
            with get_session() as session:
                project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == project_id).first()
                if not project:
                    raise HTTPException(status_code=404, detail="Project not found")
                # One scope: activating the project also activates its board.
                _, board = set_active_project(session, project_id)
                linked_board_name = board.name if board is not None else None
                session.commit()
                try:
                    from distr.core.workspace_memory.provision import bootstrap_project
                    from distr.core.workspace_memory.sync import sync_projection_for_project

                    bootstrap_project(project_id)
                    sync_projection_for_project(project_id)
                except Exception:
                    logger.debug("set_project_in_use: workspace sync failed", exc_info=True)
                return JSONResponse({"success": True, "linked_board": linked_board_name})
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to set project in use: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=str(e))

    @router.post("/projects")
    async def create_project(request: Request):
        """Create a new project with optional name and folder."""
        try:
            from distr.core.db import get_session
            from distr.core.db.projects import Project
            body = {}
            try:
                body = await request.json()
            except Exception:
                pass
            name = (body.get("name") or "").strip() or "New Project"
            folder = (body.get("folder_location") or "").strip()
            coding_backend = _project_create_backend(body)
            with get_session() as session:
                max_position = max((p.position or 0) for p in session.query(Project).all()) if session.query(Project).count() else -1
                project = Project(
                    name=name,
                    description="",
                    notes="",
                    folder_location=folder,
                    additional_trigger_words="[]",
                    coding_backend=coding_backend,
                    coding_backend_model=(body.get("coding_backend_model") or "").strip(),
                    position=max_position + 1,
                )
                session.add(project)
                session.flush()
                ensure_project_boards(session)
                session.commit()
                session.refresh(project)
                from distr.core.tensology_project_sync import invalidate_project_sync
                invalidate_project_sync()
                try:
                    from distr.core.workspace_memory.provision import bootstrap_project

                    bootstrap_project(project.id)
                except Exception:
                    logger.debug("create_project: workspace bootstrap failed", exc_info=True)
                return JSONResponse({"id": project.id, "success": True})
        except Exception as e:
            logger.error(f"Failed to create project: {e}", exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.post("/projects/import-tensology")
    async def import_tensology_project(request: Request):
        from distr.core.tensology_project_import import MAX_MANIFEST_BYTES, StarterImportError, import_starter, parse_manifest
        from distr.gui.web.security import is_allowed_local_origin, require_internal_token_request

        require_internal_token_request(request)
        origin = request.headers.get("origin")
        if not is_allowed_local_origin(origin) or origin != f"{request.url.scheme}://{request.url.netloc}":
            raise HTTPException(status_code=403, detail="Open Projects in your local DecisionsAI app to import this file.")
        if request.headers.get("content-type", "").partition(";")[0].strip() != "application/json":
            raise HTTPException(status_code=415, detail="Choose the JSON project file downloaded from Tensology.")
        payload = bytearray()
        async for chunk in request.stream():
            if len(chunk) + len(payload) > MAX_MANIFEST_BYTES:
                raise HTTPException(status_code=413, detail="Choose a Tensology project file smaller than 8 KB.")
            payload.extend(chunk)
        try:
            manifest = parse_manifest(bytes(payload))
            project_id, created = await run_in_threadpool(import_starter, manifest)
        except StarterImportError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except Exception as exc:
            logger.exception("Tensology project import failed")
            raise HTTPException(status_code=500, detail="The project could not be imported. Try again.") from exc
        return {"id": project_id, "created": created}

    @router.patch("/projects/{project_id}")
    async def update_project(project_id: int, request: Request):
        """Update the small project identity fields used by shared work surfaces."""
        try:
            from distr.core.db import get_session
            from distr.core.db.kanban import KanbanBoard
            from distr.core.db.projects import Project

            body = await request.json()
            if not isinstance(body, dict):
                raise HTTPException(status_code=400, detail="Project update must be an object")
            with get_session() as session:
                project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == project_id).first()
                if not project:
                    raise HTTPException(status_code=404, detail="Project not found")
                if "name" in body:
                    name = str(body.get("name") or "").strip()
                    if not name:
                        raise HTTPException(status_code=422, detail="Project name is required")
                    project.name = name
                if "folder_location" in body:
                    project.folder_location = str(body.get("folder_location") or "").strip()
                board = session.get(KanbanBoard, int(project.kanban_board_id or 0))
                if (
                    board is not None
                    and board.source in {None, "database", "decisions", "local"}
                    and int(board.default_project_id or 0) == int(project.id)
                ):
                    board.name = project.name
                session.commit()
                session.refresh(project)
                from distr.core.tensology_project_sync import invalidate_project_sync
                invalidate_project_sync()
                return JSONResponse(
                    {
                        "id": project.id,
                        "name": project.name or "",
                        "description": project.description or "",
                        "folder_location": project.folder_location or "",
                        "in_use": bool(project.in_use),
                        "coding_backend": _backend_id_for_project(project),
                        "provider": project.provider or "",
                        "board_name": project.board_name or "",
                    }
                )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to update project: {e}", exc_info=True)
            return JSONResponse({"detail": str(e)}, status_code=500)

    @router.delete("/projects/{project_id}")
    async def delete_project(project_id: int):
        """Remove active delivery scope while preserving historical identity."""
        from distr.core.db import get_session
        from distr.core.db.projects import Project
        from distr.core.tensology_project_removals import remove_project, RemovalBlocked, ProjectBusy
        from distr.core.tensology_project_sync import invalidate_project_sync
        try:
            with get_session() as session:
                if session.get(Project, project_id) is None:
                    raise HTTPException(status_code=404, detail="Project not found")
                remove_project(session, project_id)
                session.commit()
            invalidate_project_sync()
            return JSONResponse({"success": True})
        except (ProjectBusy, RemovalBlocked) as exc:
            raise HTTPException(status_code=409, detail=str(exc))

    @router.get("/projects/{project_id}/kanban-board")
    async def get_project_kanban_board(project_id: int):
        """Return the kanban board linked to this project, or null if none exists."""
        try:
            from distr.core.db import get_session
            from distr.core.db.projects import Project
            from distr.core.db.kanban import KanbanBoard
            with get_session() as session:
                project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == project_id).first()
                if not project:
                    raise HTTPException(status_code=404, detail="Project not found")
                # First check the explicit kanban_board_id link (new method)
                if project.kanban_board_id:
                    board = session.query(KanbanBoard).filter(KanbanBoard.id == project.kanban_board_id).first()
                    if board:
                        return JSONResponse({"board": {"id": board.id, "name": board.name}})
                # Fallback: check for a board with default_project_id pointing to this project
                board = session.query(KanbanBoard).filter(
                    KanbanBoard.default_project_id == project_id
                ).first()
                if board:
                    return JSONResponse({"board": {"id": board.id, "name": board.name}})
                # Also check for a board whose name matches the project name
                board = session.query(KanbanBoard).filter(
                    KanbanBoard.name == project.name
                ).first()
                if board:
                    return JSONResponse({"board": {"id": board.id, "name": board.name}})
                return JSONResponse({"board": None})
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to get kanban board for project: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=str(e))

    @router.post("/projects/{project_id}/kanban-board")
    async def create_project_kanban_board(project_id: int):
        """Create a kanban board for this project, named after the project, and link it."""
        try:
            from distr.core.db import get_session
            from distr.core.db.projects import Project
            from distr.core.db.kanban import KanbanBoard
            with get_session() as session:
                project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == project_id).first()
                if not project:
                    raise HTTPException(status_code=404, detail="Project not found")
                # Check if one already exists
                existing = session.query(KanbanBoard).filter(
                    KanbanBoard.default_project_id == project_id
                ).first()
                if not existing:
                    existing = session.query(KanbanBoard).filter(
                        KanbanBoard.name == project.name
                    ).first()
                if existing:
                    # Link it if not already linked
                    if not existing.default_project_id:
                        existing.default_project_id = project_id
                    # Set the explicit kanban_board_id link
                    project.kanban_board_id = existing.id
                    session.commit()
                    return JSONResponse({"board": {"id": existing.id, "name": existing.name}, "created": False})
                board = KanbanBoard(name=project.name, description=f"Board for project: {project.name}", source="database", default_project_id=project_id)
                session.add(board)
                session.flush()
                # Set the explicit kanban_board_id link
                project.kanban_board_id = board.id
                session.commit()
                
                ensure_delivery_lanes(session, board.id)
                session.flush()
                return JSONResponse({"board": {"id": board.id, "name": board.name}, "created": True})
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"Failed to create kanban board for project: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=str(e))

    # ── CLI: send instruction & audit trail ──

    @router.post("/projects/{project_id}/cli")
    async def send_cli_instruction(project_id: int, request: Request):
        """Send an instruction to the selected project coding CLI backend."""
        try:
            body = await request.json()
            instruction = (body.get("instruction") or "").strip()
            if not instruction:
                return JSONResponse({"success": False, "error": "instruction required"}, status_code=400)

            from distr.core.db import get_session
            from distr.core.db.projects import Project
            with get_session() as session:
                project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == project_id).first()
                if not project:
                    raise HTTPException(status_code=404, detail="Project not found")
                folder = project.folder_location or ""
                project_name = project.name or ""
                backend_id = _backend_id_for_project(project)

            if not folder:
                return JSONResponse({"success": False, "error": "Project has no folder set"}, status_code=400)

            # Log to current chat
            chat_id = None
            try:
                from distr.core.settings import load_settings_from_db
                settings = load_settings_from_db()
                from distr.core.chat import ChatService
                chat_id = ChatService.get_current_chat_id()
                if chat_id:
                    ChatService.add_message(int(chat_id), "user", f"[{backend_id}: {project_name}] {instruction}")
            except Exception as e:
                logger.debug(f"Could not log CLI instruction to chat: {e}")

            # Create audit workflow to track this execution
            from distr.core.db.workflow import AutoWorkflow, AutoWorkflowStep
            with get_session() as session:
                audit = AutoWorkflow(
                    name=f"[Project: {project_name}] {instruction}",
                    status="in_progress",
                    chat_id=int(chat_id) if chat_id else None,
                    workflow_type="project_cli",
                )
                session.add(audit)
                session.flush()
                step = AutoWorkflowStep(
                    workflow_id=audit.id,
                    position=0,
                    name=f"{backend_id} backend",
                    instruction=instruction,
                    status="running",
                    tool_used=backend_id,
                )
                session.add(step)
                session.commit()
                audit_id = audit.id
                step_id = step.id

            from types import SimpleNamespace
            from distr.core.project_cli_backends import run_project_task

            project_ref = SimpleNamespace(
                id=project_id,
                name=project_name,
                folder_location=folder,
                coding_backend=backend_id,
            )
            result = await run_project_task(
                project_ref,
                instruction,
                chat_id=int(chat_id) if chat_id else None,
                audit_id=audit_id,
                origin="cli",
            )

            status = "completed" if result.success else "failed"
            with get_session() as session:
                step = session.query(AutoWorkflowStep).filter(AutoWorkflowStep.id == step_id).first()
                audit = session.query(AutoWorkflow).filter(AutoWorkflow.id == audit_id).first()
                if step:
                    step.status = status
                    step.result = (result.output or result.error or "")[:3000]
                    step.tool_used = result.backend_id
                if audit:
                    audit.status = status
                session.commit()

            if chat_id:
                try:
                    from distr.core.chat import ChatService
                    if result.success:
                        msg = result.output[:1500] if result.output else "Instruction sent. Check the CLI tab for progress."
                    else:
                        msg = f"Backend failed: {result.error or 'Unknown error'}"
                    ChatService.add_message(int(chat_id), "assistant", f"[{result.backend_id}: {project_name}] {msg}")
                except Exception:
                    pass

            payload = result.to_dict()
            payload["success"] = result.success
            if not result.success:
                return JSONResponse(payload, status_code=400)
            return JSONResponse(payload)
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"CLI instruction failed: {e}", exc_info=True)
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)

    @router.get("/projects/{project_id}/cli/audit")
    async def get_cli_audit(project_id: int):
        """Get audit trail of project CLI backend actions for a project."""
        try:
            from distr.core.db import get_session
            from distr.core.db.projects import Project
            from distr.core.db.workflow import AutoWorkflow, AutoWorkflowStep

            with get_session() as session:
                project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == project_id).first()
                if not project:
                    raise HTTPException(status_code=404, detail="Project not found")
                project_name = project.name or ""

                # Find project CLI workflows for this project. Include legacy
                # pi_agent rows so existing audit history remains visible.
                prefix = f"[Project: {project_name}]"
                workflows = (
                    session.query(AutoWorkflow)
                    .filter(
                        AutoWorkflow.name.like(f"{prefix}%"),
                        AutoWorkflow.workflow_type.in_(["project_cli", "pi_agent"]),
                    )
                    .order_by(AutoWorkflow.created_date.desc())
                    .limit(50)
                    .all()
                )

                result = []
                for w in workflows:
                    steps = (
                        session.query(AutoWorkflowStep)
                        .filter(AutoWorkflowStep.workflow_id == w.id)
                        .order_by(AutoWorkflowStep.position)
                        .all()
                    )
                    result.append({
                        "id": w.id,
                        "instruction": (w.name or "").replace(prefix, "").strip(),
                        "status": w.status,
                        "created": w.created_date.isoformat() if w.created_date else None,
                        "steps": [
                            {
                                "id": st.id,
                                "title": st.name,
                                "status": st.status,
                                "result": (st.result or "")[:300],
                                "tool": st.tool_used or "",
                            }
                            for st in steps
                        ],
                    })
                return JSONResponse({"sessions": result})
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"CLI audit failed: {e}", exc_info=True)
            return JSONResponse({"sessions": []})


    # ── Pi coding agent management ──

    @router.get("/pi/status")
    async def get_pi_status():
        """Check if pi coding agent is installed and get version."""
        from distr.core.pi_rpc import PiRpcSession
        pi_path = PiRpcSession.find_pi()
        if not pi_path:
            return JSONResponse({"installed": False, "version": None, "path": None, "running": False})
        try:
            import subprocess
            version = subprocess.run([pi_path, "--version"], capture_output=True, text=True, timeout=5)
            ver_str = version.stdout.strip().split("\n")[0] if version.returncode == 0 else None
        except Exception:
            ver_str = None
        # Check if any RPC sessions are alive
        from distr.core.pi_rpc import _rpc_sessions
        running = any(s.is_alive for s in _rpc_sessions.values())
        return JSONResponse({
            "installed": True,
            "version": ver_str,
            "path": pi_path,
            "running": running,
        })

    @router.post("/pi/login")
    async def pi_login():
        """Trigger pi login (opens browser for auth)."""
        from distr.core.pi_rpc import PiRpcSession
        pi_path = PiRpcSession.find_pi()
        if not pi_path:
            return JSONResponse({"success": False, "error": "Pi is not installed. Run: npm install -g @earendil-works/pi-coding-agent"}, status_code=400)
        try:
            import subprocess
            subprocess.Popen([pi_path, "/login"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return JSONResponse({"success": True, "message": "Login started — check your browser"})
        except Exception as e:
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)

    @router.post("/pi/logout")
    async def pi_logout():
        """Logout from pi."""
        from distr.core.pi_rpc import PiRpcSession
        pi_path = PiRpcSession.find_pi()
        if not pi_path:
            return JSONResponse({"success": False, "error": "Pi is not installed"}, status_code=400)
        try:
            import subprocess
            result = subprocess.run([pi_path, "/logout"], capture_output=True, text=True, timeout=10)
            return JSONResponse({"success": result.returncode == 0, "output": result.stdout.strip()})
        except Exception as e:
            return JSONResponse({"success": False, "error": str(e)}, status_code=500)


    # ── SSE: real-time audit log updates ──

    @router.get("/projects/{project_id}/cli/stream")
    async def stream_cli_audit(project_id: int):
        """SSE endpoint — pushes an event whenever the project's pi agent audit changes."""
        import asyncio
        from fastapi.responses import StreamingResponse

        async def event_generator():
            last_version = 0
            while True:
                try:
                    from distr.core.db import get_session
                    from distr.core.db.projects import Project
                    from distr.core.db.workflow import AutoWorkflow
                    with get_session() as session:
                        project = session.query(Project).filter(Project.deleted_at.is_(None), Project.id == project_id).first()
                        if not project:
                            yield "data: {\"error\": \"project not found\"}\n\n"
                            return
                        prefix = f"[Project: {project.name or ''}]"
                        # Get latest workflow modified time as version
                        latest = (
                            session.query(AutoWorkflow)
                            .filter(
                                AutoWorkflow.name.like(f"{prefix}%"),
                                AutoWorkflow.workflow_type.in_(["project_cli", "pi_agent"]),
                            )
                            .order_by(AutoWorkflow.modified_date.desc())
                            .first()
                        )
                        version = int(latest.modified_date.timestamp() * 1000) if latest and latest.modified_date else 0
                        if version != last_version:
                            last_version = version
                            yield f"data: {{\"version\": {version}, \"refresh\": true}}\n\n"
                except Exception:
                    pass
                await asyncio.sleep(1.5)

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ── Terminal: WebSocket (pi RPC mode) + buffer + overview ───────







    # ── Startup instructions: one PTY per line (Projects → Startup tab) ─────
