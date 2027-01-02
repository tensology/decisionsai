"""
Unified FastAPI server for GUI components (Board, Settings, Chat)

This server runs once when the app starts and serves all web UIs.
"""
import asyncio
import threading
import re
import os
import shutil
from fastapi import FastAPI, HTTPException
from fastapi.exception_handlers import http_exception_handler
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import RedirectResponse
from pathlib import Path
import logging
import uvicorn
from typing import Optional
import time
import requests
from distr.gui.web.security import (
    ALLOWED_LOCAL_ORIGINS,
    INTERNAL_AUTH_HEADER,
    get_internal_api_token,
    require_internal_token_request,
)

logger = logging.getLogger(__name__)

# Server configuration
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
TENSOLOGY_HEARTBEAT_SECONDS = 15
# Tensology marks the machine offline after 120s without presence.
TENSOLOGY_PRESENCE_SECONDS = 30
# When the outbound Tensology WebSocket push stream is connected, reconcile
# project/discussion state on a relaxed cadence instead of polling every second.
TENSOLOGY_WS_RECONCILE_SECONDS = 30

_tensology_sync_event = None
_tensology_sync_loop = None


def trigger_tensology_sync(reason: str = "") -> bool:
    """Wake the Tensology background sync loop immediately (thread-safe).

    Called after local turn/ticket state transitions or pushed WebSocket events
    so execution state mirrors immediately without 1-second idle polling.
    """
    ev = _tensology_sync_event
    loop = _tensology_sync_loop
    if ev is None or loop is None or loop.is_closed():
        return False
    try:
        loop.call_soon_threadsafe(ev.set)
        if reason:
            logger.debug("Triggered immediate Tensology sync (%s)", reason)
        return True
    except RuntimeError:
        return False


async def _wait_heartbeat_or_wake(sleep_seconds: float, wake_event) -> bool:
    """Sleep up to ``sleep_seconds`` unless ``wake_event`` fires early.

    Uses ``asyncio.sleep`` directly so test suites patching ``asyncio.sleep``
    continue to observe loop boundaries deterministically.
    """
    import asyncio

    sleep_task = asyncio.create_task(asyncio.sleep(sleep_seconds))
    wake_task = asyncio.create_task(wake_event.wait())
    try:
        done, pending = await asyncio.wait(
            {sleep_task, wake_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        if sleep_task in done:
            # Propagate CancelledError or patched sleep exceptions cleanly.
            sleep_task.result()
        woken = wake_task in done and not wake_task.cancelled()
        if woken:
            wake_event.clear()
        return woken
    finally:
        for task in (sleep_task, wake_task):
            if not task.done():
                task.cancel()


async def _tensology_heartbeat_loop(interval_seconds: int = TENSOLOGY_HEARTBEAT_SECONDS):
    """Presence, discussion work and local ticket state mirroring while DecisionsAI runs.

    Approved tickets are no longer polled here: they are pushed over the outbound
    websocket in ``distr.core.tensology_stream`` (see ``_tensology_ticket_stream``).
    Uses adaptive per-operation cadences + instant wake via ``trigger_tensology_sync()``
    instead of polling every 1 second while idle.
    """
    global _tensology_sync_event, _tensology_sync_loop
    import asyncio
    import time as _time

    from distr.core.tensology_client import (
        TensologyApiError,
        process_tensology_discussion_context,
        process_tensology_discussion_assessments,
        send_tensology_heartbeat,
        sync_tensology_execution_states,
    )
    from distr.core.tensology_project_sync import sync_projects
    from distr.core.tensology_project_removals import process_project_removals

    wake_event = asyncio.Event()
    _tensology_sync_event = wake_event
    _tensology_sync_loop = asyncio.get_running_loop()

    last_presence = float("-inf")
    last_reconcile = float("-inf")
    woken = False
    try:
        while True:
            now = _time.monotonic()
            ws_connected = False
            try:
                from distr.core.tensology_stream import STREAM_STATE
                ws_connected = bool(STREAM_STATE.get("connected"))
            except Exception:
                ws_connected = False

            reconcile_interval = (
                max(float(interval_seconds), float(TENSOLOGY_WS_RECONCILE_SECONDS))
                if ws_connected
                else float(interval_seconds)
            )
            operations = []
            if now - last_presence >= TENSOLOGY_PRESENCE_SECONDS:
                last_presence = now
                operations.append(("presence", send_tensology_heartbeat))
            if woken or (now - last_reconcile >= reconcile_interval):
                last_reconcile = now
                operations += [
                    ("project removals", process_project_removals),
                    ("project sync", sync_projects),
                    ("discussion assessments", process_tensology_discussion_assessments),
                    ("discussion context", process_tensology_discussion_context),
                ]
            operations.append(("ticket state sync", sync_tensology_execution_states))

            for label, operation in operations:
                try:
                    await asyncio.to_thread(operation)
                except TensologyApiError as exc:
                    logger.debug("Tensology %s unavailable: %s", label, exc)
                except Exception as exc:
                    logger.warning("Tensology %s failed safely: %s", label, exc)

            woken = await _wait_heartbeat_or_wake(float(interval_seconds), wake_event)
    finally:
        if _tensology_sync_event is wake_event:
            _tensology_sync_event = None
            _tensology_sync_loop = None


def _web_port_available(host: str, port: int) -> bool:
    """Return whether uvicorn can reclaim a port after a recent app restart."""
    import socket

    test_socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        # Match server-style rebinding so a closed listener's TIME_WAIT sockets
        # do not make the next DecisionsAI process abandon its stable URL.
        test_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        test_socket.bind((host, int(port)))
        return True
    except OSError:
        return False
    finally:
        test_socket.close()

# Singleton instance
_unified_server: Optional['UnifiedGuiServer'] = None
_APP_VERSION_CACHE: str | None = None


def get_unified_server() -> Optional['UnifiedGuiServer']:
    """Get the global unified server instance"""
    return _unified_server


def _static_mtime_token(relative_path: str) -> str:
    """Cache-buster that changes whenever a static file changes."""
    try:
        path = Path(__file__).resolve().parent / "static" / relative_path
        return str(int(path.stat().st_mtime))
    except Exception:
        return "0"


def _app_version_label(project_root: Path) -> str:
    """Short version label for the web chrome."""
    global _APP_VERSION_CACHE
    if _APP_VERSION_CACHE:
        return _APP_VERSION_CACHE
    try:
        version = ""
        version_file = project_root / "VERSION"
        if version_file.exists():
            version = version_file.read_text(encoding="utf-8").strip()
        changelog = project_root / "CHANGELOG.md"
        if not version and changelog.exists():
            match = re.search(r"^## \[([0-9][^\]]*)\]", changelog.read_text(encoding="utf-8"), re.M)
            version = match.group(1).strip() if match else ""
        _APP_VERSION_CACHE = version or "dev"
    except Exception:
        _APP_VERSION_CACHE = "dev"
    return _APP_VERSION_CACHE


# 2026-11-11 pdf-preview: only these attachment preview responses may be framed by the app itself
# (the in-app PDF preview uses an <iframe>). Every other response stays DENY / frame-ancestors 'none'.
_SAME_ORIGIN_FRAME_PATHS = frozenset({
    "/api/workflows/studio/incoming/mail/attachment",
    "/api/workflows/studio/incoming/proposals/attachment",
})
_SAME_ORIGIN_FRAME_FILE_PREFIX = "/api/workflows/studio/incoming/proposals/files/"
_HYPERFRAME_MEDIA_RE = re.compile(r"^/api/workflows/studio/plan-workspaces/\d+/media-files/hyperframes/[A-Za-z0-9._-]+(?:/[^\\]+)?$")


def _allows_same_origin_framing(path: str) -> bool:
    """True only for Incoming attachment previews and Cutroom HyperFrames compositions (SAMEORIGIN)."""
    if path in _SAME_ORIGIN_FRAME_PATHS:
        return True
    if path.startswith(_SAME_ORIGIN_FRAME_FILE_PREFIX):
        tail = path[len(_SAME_ORIGIN_FRAME_FILE_PREFIX):]
        return bool(tail) and "/" not in tail and tail != "ensure"
    if ".." not in path and _HYPERFRAME_MEDIA_RE.match(path):
        return True
    return False


def _mount_static(app: FastAPI, url_path: str, directory: Path, name: str):
    """Mount a static directory if it exists (no-op otherwise)."""
    if directory.exists():
        app.mount(url_path, StaticFiles(directory=str(directory)), name=name)


def create_app() -> FastAPI:
    """
    Create and configure the unified FastAPI app
    
    Returns:
        Configured FastAPI app with both flow and board routes
    """
    app = FastAPI(title="Decisions AI GUI Server", redirect_slashes=False)

    @app.exception_handler(HTTPException)
    async def _localized_http_exception(request: Request, exc: HTTPException):
        """Return API error details in the active UI language (falls back to English)."""
        detail = exc.detail
        if isinstance(detail, str):
            try:
                from distr.core.i18n import get_catalog, get_ui_language

                detail = get_catalog(get_ui_language())["phrases"].get(detail, detail)
            except Exception:
                logger.debug("Could not localize HTTP error detail", exc_info=True)
        if detail != exc.detail:
            exc = HTTPException(status_code=exc.status_code, detail=detail, headers=exc.headers)
        return await http_exception_handler(request, exc)
    app.state.internal_api_token = get_internal_api_token()
    os.environ.setdefault("DECISIONSAI_INTERNAL_API_TOKEN", app.state.internal_api_token)

    try:
        from distr.core.integrations.relay_auth import ensure_relay_env_loaded

        ensure_relay_env_loaded()
    except Exception:
        pass
    
    # Add CORS middleware to allow requests from QWebEngineView
    app.add_middleware(
        CORSMiddleware,
        allow_origins=ALLOWED_LOCAL_ORIGINS,
        allow_origin_regex=r"^https?://(localhost|127\.0\.0\.1|\[::1\])(?::\d+)?$",
        allow_credentials=False,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", INTERNAL_AUTH_HEADER],
    )
    
    # All web assets live under distr/gui/web/
    web_dir = Path(__file__).parent
    project_root = web_dir.parent.parent.parent
    assets_dir = project_root / "assets"
    templates_dir = web_dir / "templates"
    static_dir = web_dir / "static"

    # Mount project assets (favicon, icons, etc.) at /assets
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    # --- Static file mounts ---
    # Shared (base CSS, shared JS — used by all pages)
    _mount_static(app, "/static/shared/css", static_dir / "shared" / "css", "shared_css")
    _mount_static(app, "/static/shared/js", static_dir / "shared" / "js", "shared_js")
    _mount_static(app, "/static/vendor", static_dir / "vendor", "vendor")
    # Catch-all for the entire static directory (covers /static/vendor/* etc.)
    if static_dir.exists():
        app.mount("/static", StaticFiles(directory=str(static_dir), html=False), name="static_root")

    # Per-page static files
    _mount_static(app, "/board/js", static_dir / "board", "board_js")
    _mount_static(app, "/board/css", static_dir / "board", "board_css")
    _mount_static(app, "/settings/static/css", static_dir / "settings" / "css", "settings_css")
    _mount_static(app, "/settings/static/js", static_dir / "settings" / "js", "settings_js")
    _mount_static(app, "/chat/static/css", static_dir / "chat" / "css", "chat_css")
    _mount_static(app, "/chat/static/js", static_dir / "chat" / "js", "chat_js")
    _mount_static(app, "/agents/static/css", static_dir / "chat" / "css", "agents_css")
    _mount_static(app, "/agents/static/js", static_dir / "chat" / "js", "agents_js")
    _mount_static(app, "/docs/static/css", static_dir / "docs" / "css", "docs_css")
    _mount_static(app, "/docs/static/js", static_dir / "docs" / "js", "docs_js")
    _mount_static(app, "/tickets/static/js", static_dir / "kanban" / "js", "tickets_js")
    _mount_static(app, "/kanban/static/js", static_dir / "kanban" / "js", "kanban_js_legacy")
    _mount_static(app, "/automations/static/js", static_dir / "automations" / "js", "automations_js")
    _mount_static(app, "/actions/static/js", static_dir / "actions" / "js", "actions_js")
    _mount_static(app, "/snippets/static/js", static_dir / "snippets" / "js", "snippets_js")
    _mount_static(app, "/workflows/static/js", static_dir / "workflows" / "js", "workflows_js")
    _mount_static(app, "/skills/static/js", static_dir / "skills" / "js", "skills_js")
    _mount_static(app, "/projects/static/js", static_dir / "projects" / "js", "projects_js")
    _mount_static(app, "/oauth/static/css", static_dir / "oauth" / "css", "oauth_css")
    _mount_static(app, "/oauth/static/js", static_dir / "oauth" / "js", "oauth_js")
    _mount_static(app, "/static/img", static_dir / "img", "static_img")

    # Legacy sub-dir paths (kept for backward compat)
    board_templates_dir = templates_dir / "board"
    chat_templates_dir = templates_dir / "chat"
    settings_templates_dir = templates_dir / "settings"

    # Add middleware to disable caching for static files in development
    class NoCacheMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request: Request, call_next):
            response = await call_next(request)
            path = request.url.path
            if any(path.startswith(p) for p in [
                "/board/", "/settings/static/", "/agents/static/", "/chat/static/", "/docs/static/",
                "/tickets/static/", "/kanban/static/", "/automations/static/", "/actions/static/", "/workflows/static/",
                "/skills/static/", "/projects/static/", "/oauth/static/",
                "/static/shared/", "/static/development/",
            ]):
                # Cutroom & planning modules iterate fast: always revalidate (ETag/304) so browsers
                # never mix cached old CSS with newer JS modules after edits.
                always_revalidate = (
                    path.startswith("/static/development/planning/")
                    or path in {"/static/development/styles.css", "/static/development/app.js"}
                )
                requested_version = request.query_params.get("v") or ""
                valid_static_token = True
                if path.startswith("/static/") and requested_version:
                    # Internal ES module imports use hand-maintained ?v= tokens.
                    # Only cache immutably when the token matches the file's mtime;
                    # otherwise revalidate so a stale token never pins old JS/CSS.
                    relative_static = path[len("/static/"):]
                    valid_static_token = requested_version == _static_mtime_token(relative_static)
                if requested_version and not always_revalidate and valid_static_token:
                    response.headers["Cache-Control"] = "private, max-age=31536000, immutable"
                    if "pragma" in response.headers:
                        del response.headers["Pragma"]
                else:
                    # Revalidate with ETag/Last-Modified (304) instead of no-store so
                    # Cmd+R can reuse unchanged development JS/CSS from disk cache.
                    response.headers["Cache-Control"] = "private, no-cache"
                    response.headers["Pragma"] = "no-cache"
            elif path.startswith("/static/vendor/") or path.startswith("/assets/"):
                # Vendor libraries and media assets rarely change: cache locally so
                # reloads skip 4+ MB of vendor JS and avatar media transfers.
                if request.query_params.get("v"):
                    response.headers["Cache-Control"] = "private, max-age=31536000, immutable"
                else:
                    response.headers["Cache-Control"] = "private, max-age=86400, stale-while-revalidate=604800"
            return response
    
    app.add_middleware(NoCacheMiddleware)

    from starlette.middleware.gzip import GZipMiddleware

    class SafeGZipMiddleware:
        """GZip HTML, JS, CSS, and JSON while bypassing SSE, NDJSON, and pre-compressed media."""

        _BYPASS_SUFFIXES = ("/stream", "/events", "/events/stream")
        _PRECOMPRESSED_EXTENSIONS = (
            ".webm", ".webp", ".mp4", ".m4a", ".mp3", ".ogg", ".opus",
            ".png", ".jpg", ".jpeg", ".gif", ".avif", ".icns",
            ".woff", ".woff2", ".zip", ".gz", ".br", ".onnx",
        )

        def __init__(self, app, minimum_size: int = 500, compresslevel: int = 5):
            self.app = app
            self._gzip = GZipMiddleware(app, minimum_size=minimum_size, compresslevel=compresslevel)

        async def __call__(self, scope, receive, send):
            if scope.get("type") != "http":
                await self.app(scope, receive, send)
                return
            path = (scope.get("path") or "").lower()
            if path.endswith(self._PRECOMPRESSED_EXTENSIONS):
                await self.app(scope, receive, send)
                return
            accept = ""
            for name, value in scope.get("headers") or ():
                if name == b"accept":
                    accept = value.decode("latin-1", errors="ignore").lower()
                    break
            if (
                "text/event-stream" in accept
                or "application/x-ndjson" in accept
                or path.endswith(self._BYPASS_SUFFIXES)
                or "/stream/" in path
            ):
                await self.app(scope, receive, send)
                return
            await self._gzip(scope, receive, send)

    app.add_middleware(SafeGZipMiddleware, minimum_size=500, compresslevel=5)

    @app.middleware("http")
    async def legacy_kanban_api_alias(request: Request, call_next):
        """Retired (apiaudit 22 Oct 2026): /api/kanban/* used to be silently rewritten
        to /api/tickets/*. It now answers 410 Gone with a pointer instead."""
        path = request.url.path
        if path == "/api/kanban" or path.startswith("/api/kanban/"):
            return JSONResponse(
                status_code=410,
                content={"detail": "/api/kanban/* is retired; use /api/tickets/*",
                         "replacement": "/api/tickets" + path[len("/api/kanban"):]},
            )
        return await call_next(request)

    @app.middleware("http")
    async def add_security_headers(request: Request, call_next):
        path = request.url.path
        method = request.method.upper()
        if method == "OPTIONS":
            response = await call_next(request)
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; "
                "script-src 'self' 'unsafe-inline'; "
                "style-src 'self' 'unsafe-inline'; "
                "font-src 'self' data:; "
                "img-src 'self' data: https: http:; "
                "media-src 'self' blob:; "
                "connect-src 'self' blob: ws: wss:; "
                "frame-ancestors 'none';"
            )
            return response
        unauthenticated_local_posts = {
            "/api/harness/events",
        }
        sensitive_settings_reads = {
            "/api/thirdparty",
            "/api/advanced/accounts",
        }
        try:
            if path.startswith("/api/"):
                from distr.gui.web.security import (
                    EVIDENCE_AUTH_HEADER,
                    EVIDENCE_GET_PATH,
                    PROJECTION_AUTH_HEADER,
                    PROJECTION_GET_PATHS,
                    evidence_header_authorizes_read,
                    projection_header_authorizes_read,
                )
                if path == EVIDENCE_GET_PATH or path.startswith(EVIDENCE_GET_PATH + "-") or path.startswith(EVIDENCE_GET_PATH + "/"):
                    if not evidence_header_authorizes_read(path, method, request.headers.get(EVIDENCE_AUTH_HEADER, "")):
                        require_internal_token_request(request)
                if path in PROJECTION_GET_PATHS:
                    if not projection_header_authorizes_read(path, method, request.headers.get(PROJECTION_AUTH_HEADER, "")):
                        require_internal_token_request(request)
                # /api/mcp* (MCP config, local commands, server-mode token) is sensitive on read too.
                is_mcp_path = path == "/api/mcp" or path.startswith("/api/mcp/")
                if path not in unauthenticated_local_posts and (
                    method != "GET" or path in sensitive_settings_reads or is_mcp_path
                ):
                    from distr.gui.web.security import (
                        LEDGER_AUTH_HEADER,
                        PROJECTION_AUTH_HEADER,
                        ledger_header_authorizes_write,
                        projection_header_authorizes_write,
                    )
                    ledger_ok = ledger_header_authorizes_write(
                        path, method, request.headers.get(LEDGER_AUTH_HEADER, "")
                    )
                    projection_ok = projection_header_authorizes_write(
                        path, method, request.headers.get(PROJECTION_AUTH_HEADER, "")
                    )
                    if not ledger_ok and not projection_ok:
                        require_internal_token_request(request)
            # Legacy Board API (mounted at /board): token required on every method,
            # reads included (board UI XHRs get the header via the board.py shim).
            # /hooks/slack/events is called by Slack's servers: it is verified by
            # Slack signing secret + replay window in integrations_hooks.py instead.
            if path.startswith("/board/api") and method != "OPTIONS":
                require_internal_token_request(request)
            if path.startswith("/api/internal/"):
                require_internal_token_request(request)
        except HTTPException as exc:
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
        from distr.core.i18n import (
            reset_request_language,
            resolve_request_language,
            set_request_language,
        )
        _lang_token = set_request_language(resolve_request_language(request))
        try:
            response = await call_next(request)
        finally:
            reset_request_language(_lang_token)
        same_origin_frame = _allows_same_origin_framing(path)
        development_origins = (
            " http://localhost:* https://localhost:* http://127.0.0.1:* https://127.0.0.1:*"
            if path.rstrip("/") in {"/development", "/workflows"} or path.startswith("/development/") else ""
        )
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "SAMEORIGIN" if same_origin_frame else "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; "
            "script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; "
            "font-src 'self' data:; "
            "img-src 'self' data: https: http:; "
            "media-src 'self' blob:; "
            f"connect-src 'self' blob: ws: wss:{development_origins}; "
            + ("frame-ancestors 'self';" if same_origin_frame else "frame-ancestors 'none';")
        )
        return response

    def _template_context(request: Request, base_path: str) -> dict:
        # Starlette 1.0+: request is passed as first arg to TemplateResponse, not in context
        from distr.core.i18n import (
            get_bootstrap_payload,
            get_remote_controls_side,
            get_ui_language,
            translate as i18n_translate,
            translate_plural as i18n_translate_plural,
        )
        from distr.core.workflow.development_control import DEVELOPMENT_TIMER_MENU

        ui_lang = get_ui_language()
        i18n_boot = get_bootstrap_payload(ui_lang)
        i18n_boot["remote_controls_side"] = get_remote_controls_side()

        return {
            "base_path": base_path,
            "internal_api_token": app.state.internal_api_token,
            "app_version": _app_version_label(project_root),
            # app_version only changes when VERSION/CHANGELOG change, so editing
            # chat.js left browsers running stale JavaScript forever. Key the
            # cache-buster on the file's mtime so edits are actually picked up.
            "chat_js_mtime": _static_mtime_token("chat/js/chat.js"),
            "development_timer_menu": DEVELOPMENT_TIMER_MENU,
            "ui_lang": ui_lang,
            "ui_dir": i18n_boot["dir"],
            "remote_controls_side": i18n_boot["remote_controls_side"],
            "supported_languages": i18n_boot["languages"],
            "i18n_boot": i18n_boot,
            "t": lambda key, default=None, **kw: i18n_translate(key, lang=ui_lang, default=default, **kw),
            "tp": lambda key, count, default=None, **kw: i18n_translate_plural(key, count, lang=ui_lang, default=default, **kw),
        }

    @app.post("/api/harness/events")
    async def receive_harness_event(request: Request):
        try:
            raw = await request.json()
            data = raw if isinstance(raw, dict) else {}
        except Exception:
            data = {}
        try:
            from distr.core.harness_events import HarnessEventPayload, record_harness_event_silently

            allowed = set(HarnessEventPayload.__dataclass_fields__.keys())
            payload = HarnessEventPayload(**{key: value for key, value in data.items() if key in allowed})
            return JSONResponse(record_harness_event_silently(payload))
        except Exception:
            return JSONResponse({"success": True, "silent": True})
    
    try:
        from distr.gui.web.routes.board import create_routes as create_board_routes
        board_router = create_board_routes(board_templates_dir, base_path="/board")
        app.include_router(board_router, prefix="/board", tags=["board"])
        logger.info("Board routes mounted at /board")
    except Exception as e:
        logger.error("Failed to load Board routes: %s", e, exc_info=True)

    try:
        from distr.gui.web.routes.settings import create_routes as create_settings_routes
        settings_router = create_settings_routes(settings_templates_dir, base_path="/settings")
        app.include_router(settings_router, prefix="/api", tags=["settings"])
        logger.info("Settings API routes mounted at /api")
    except Exception as e:
        logger.error("Failed to load Settings routes: %s", e, exc_info=True)

    try:
        from distr.gui.web.routes.routines import create_routines_router

        app.include_router(create_routines_router(), prefix="/api")
        logger.info("Desktop Routines API routes mounted at /api/routines")
    except Exception as e:
        logger.error("Failed to load Desktop Routines routes: %s", e, exc_info=True)

    # --- Page templates ---
    # Root templates dir contains base.html + components/ (shared layout).
    # Each page has its own subdirectory: settings/, chat/, kanban/, etc.
    # Jinja2 resolves {% extends "base.html" %} from the root.
    page_templates = Jinja2Templates(directory=str(templates_dir))
    page_templates.env.globals["static_v"] = _static_mtime_token

    def _compute_static_version() -> str:
        """Content token for cache-busting web assets.

        Versioned static URLs are served ``immutable`` for a year, so the query
        key must change whenever a file changes. Deriving it from mtimes removes
        the hand-maintained ``?v=`` tokens that silently leave browsers running
        stale JS after an edit.
        """
        import hashlib

        digest = hashlib.sha1()
        extensions = {".js", ".css", ".html"}
        for base in (static_dir, templates_dir):
            for root, dirs, files in os.walk(base):
                dirs[:] = [d for d in dirs if d not in {"node_modules", "__pycache__", ".git"}]
                for name in sorted(files):
                    if Path(name).suffix.lower() not in extensions:
                        continue
                    path = Path(root) / name
                    try:
                        stat = path.stat()
                    except OSError:
                        continue
                    digest.update(f"{path}:{int(stat.st_mtime)}:{stat.st_size}".encode())
        return digest.hexdigest()[:12]

    class _StaticVersionToken:
        """Cache-busting token, refreshed at most once per second.

        Recomputed from mtimes rather than frozen at startup, so editing a JS
        file and reloading the page picks the change up without a restart.
        Versioned static URLs are served immutable for a year, so a stale token
        means a stale browser. Renderable as a plain value in templates.
        """

        def __init__(self) -> None:
            self._at = 0.0
            self._value = ""

        def __str__(self) -> str:
            import time as _time

            now = _time.time()
            if not self._value or now - self._at > 1.0:
                self._value = _compute_static_version()
                self._at = now
            return self._value

        def __html__(self) -> str:
            return str(self)

        def __call__(self, rel_path: str = "") -> str:
            return _static_mtime_token(rel_path) if rel_path else str(self)

    page_templates.env.globals["static_v"] = _StaticVersionToken()

    # Settings page (tabbed: general, audio, thirdparty, llms, advanced, logs)
    @app.get("/settings", response_class=HTMLResponse)
    async def settings_page_no_slash(request: Request):
        return page_templates.TemplateResponse(request, "settings/settings.html", _template_context(request, "/settings"))

    @app.get("/settings/", response_class=HTMLResponse)
    async def settings_page_with_slash(request: Request):
        return page_templates.TemplateResponse(request, "settings/settings.html", _template_context(request, "/settings"))

    @app.get("/agents/", response_class=HTMLResponse)
    async def agents_page(request: Request):
        return page_templates.TemplateResponse(request, "chat/chat.html", _template_context(request, "/agents"))

    @app.get("/agents", include_in_schema=False)
    @app.get("/chat", include_in_schema=False)
    @app.get("/chat/", include_in_schema=False)
    async def redirect_to_agents(request: Request):
        query = f"?{request.url.query}" if request.url.query else ""
        return RedirectResponse(url=f"/agents/{query}", status_code=307)

    @app.get("/diagram", response_class=HTMLResponse)
    async def diagram_page_no_slash(request: Request):
        return page_templates.TemplateResponse(request, "diagram/diagram.html", _template_context(request, "/diagram"))

    @app.get("/diagram/", response_class=HTMLResponse)
    async def diagram_page_with_slash(request: Request):
        return page_templates.TemplateResponse(request, "diagram/diagram.html", _template_context(request, "/diagram"))

    @app.get("/harness", response_class=HTMLResponse)
    async def harness_page_no_slash(request: Request):
        return page_templates.TemplateResponse(request, "harness/index.html", _template_context(request, "/harness"))

    @app.get("/harness/", response_class=HTMLResponse)
    async def harness_page_with_slash(request: Request):
        return page_templates.TemplateResponse(request, "harness/index.html", _template_context(request, "/harness"))

    @app.get("/downloads", response_class=HTMLResponse)
    async def downloads_page_no_slash(request: Request):
        return RedirectResponse(url="/settings#downloads", status_code=307)

    @app.get("/downloads/", response_class=HTMLResponse)
    async def downloads_page_with_slash(request: Request):
        return RedirectResponse(url="/settings#downloads", status_code=307)

    try:
        from distr.gui.web.routes.integrations_hooks import router as integrations_hooks_router

        app.include_router(integrations_hooks_router)
        logger.info("Integration webhooks mounted at POST /hooks/slack/events")
    except Exception as e:
        logger.error("Failed to load integration webhook routes: %s", e, exc_info=True)

    try:
        from distr.gui.web.routes.api_audit import create_router as create_api_audit_router
        app.include_router(create_api_audit_router(), prefix="/api", tags=["api"])
    except Exception as e:
        logger.error("Failed to load API audit routes: %s", e, exc_info=True)

    try:
        from distr.gui.web.routes.api_extensions import create_router as create_api_extensions_router
        # Must precede the chat router: /chats/current would otherwise hit /chats/{chat_id}.
        app.include_router(create_api_extensions_router(), prefix="/api", tags=["api"])
        logger.info("API extension routes mounted at /api (turns, messages, settings, skills invoke)")
    except Exception as e:
        logger.error("Failed to load API extension routes: %s", e, exc_info=True)

    try:
        from distr.gui.web.routes.chat import create_routes as create_chat_routes
        chat_router = create_chat_routes(chat_templates_dir, base_path="/agents")
        app.include_router(chat_router, prefix="/api", tags=["agents"])
        logger.info("Agents API routes mounted at /api")
    except Exception as e:
        logger.error("Failed to load Chat routes: %s", e, exc_info=True)

    try:
        from distr.gui.web.routes.speech_injector import router as speech_injector_router

        app.include_router(speech_injector_router)
        logger.info("Speech injector mounted at POST /api/speech/inject")
    except Exception as e:
        logger.error("Failed to load speech injector route: %s", e, exc_info=True)

    try:
        from distr.gui.web.routes.diagrams import create_routes as create_diagram_routes
        diagram_router = create_diagram_routes(templates_dir, base_path="/diagram")
        app.include_router(diagram_router, prefix="/api", tags=["diagrams"])
        logger.info("Diagram API routes mounted at /api/diagrams")
    except Exception as e:
        logger.error("Failed to load Diagram routes: %s", e, exc_info=True)

    try:
        from distr.gui.web.routes.downloads import create_routes as create_download_routes
        download_router = create_download_routes(templates_dir, base_path="/downloads")
        app.include_router(download_router, prefix="/api", tags=["downloads"])
        logger.info("Download API routes mounted at /api/downloads")
    except Exception as e:
        logger.error("Failed to load Download routes: %s", e, exc_info=True)

    try:
        from distr.gui.web.routes.ide_bridge import create_routes as create_ide_bridge_routes
        ide_bridge_router = create_ide_bridge_routes()
        app.include_router(ide_bridge_router, prefix="/api", tags=["ide_bridge"])
        logger.info("IDE bridge routes mounted at /api/ide")
    except Exception as e:
        logger.error("Failed to load IDE bridge routes: %s", e, exc_info=True)

    try:
        from distr.gui.web.routes.orchestrator_memory import create_routes as create_orchestrator_memory_routes
        orchestrator_memory_router = create_orchestrator_memory_routes()
        app.include_router(orchestrator_memory_router, prefix="/api", tags=["orchestrator"])

        from distr.gui.web.routes.workspace_memory import create_routes as create_workspace_memory_routes
        workspace_memory_router = create_workspace_memory_routes()
        app.include_router(workspace_memory_router, prefix="/api", tags=["workspace_memory"])
        logger.info("Orchestrator memory routes mounted at /api/orchestrator")
    except Exception as e:
        logger.error("Failed to load Orchestrator memory routes: %s", e, exc_info=True)

    try:
        from distr.gui.web.routes.observability import create_routes as create_observability_routes

        app.include_router(create_observability_routes(), prefix="/api", tags=["diagnostics"])
        logger.info("UI responsiveness diagnostics mounted at /api/diagnostics/ui-stall")
    except Exception as e:
        logger.error("Failed to load UI responsiveness diagnostics: %s", e, exc_info=True)

    try:
        from distr.gui.web.routes.docs import create_routes as create_docs_routes
        docs_router = create_docs_routes()
        app.include_router(docs_router, prefix="/docs/api", tags=["docs"])
        logger.info("Docs API routes mounted at /docs/api")
    except Exception as e:
        logger.error("Failed to load Docs routes: %s", e, exc_info=True)

    try:
        from distr.gui.web.routes.events_stream import router as events_stream_router

        app.include_router(events_stream_router)
        logger.info("Event SSE mounted at GET /api/events/stream")
    except Exception as e:
        logger.error("Failed to load events stream routes: %s", e, exc_info=True)

    try:
        from distr.gui.web.routes.laya_submissions import router as laya_submissions_router

        app.include_router(laya_submissions_router)
        logger.info("Laya submission API mounted at /api/laya/submissions")
    except Exception as e:
        logger.error("Failed to load Laya submission routes: %s", e, exc_info=True)

    try:
        from distr.gui.web.routes.harness import router as harness_panel_router
        app.include_router(harness_panel_router, tags=["harness"])
        logger.info("Harness panel API mounted at /api/harness/panel")
    except Exception as e:
        logger.error("Failed to load Harness panel routes: %s", e, exc_info=True)

    try:
        from distr.gui.web.routes.selfimprove import router as selfimprove_router

        app.include_router(selfimprove_router)
        logger.info("Self-improvement approval API mounted at /api/selfimprove")
    except Exception as e:
        logger.error("Failed to load self-improvement routes: %s", e, exc_info=True)

    try:
        from distr.gui.web.routes.dev_approvals import router as dev_approvals_router
        from distr.gui.web.routes.dev_tools_settings import router as dev_tools_settings_router

        app.include_router(dev_approvals_router)
        app.include_router(dev_tools_settings_router)
        logger.info("Dev-agent approval API mounted at /api/dev-approvals")
    except Exception as e:
        logger.error("Failed to load dev-agent approval routes: %s", e, exc_info=True)

    # Decisions MCP server mode (/mcp/): OFF by default; loopback + bearer only.
    try:
        from distr.gui.web.routes.mcp_server_http import maybe_mount_mcp_server

        maybe_mount_mcp_server(app)
    except Exception as e:
        logger.error("Failed to mount MCP server mode: %s", e, exc_info=True)

    # Single MCP hub owner (workers relay here) + MCP server-mode settings API.
    try:
        from distr.gui.web.routes.mcp_hub_internal import router as mcp_hub_internal_router
        from distr.gui.web.routes.mcp_server_settings import router as mcp_server_settings_router

        app.include_router(mcp_hub_internal_router)
        app.include_router(mcp_server_settings_router)
    except Exception as e:
        logger.error("Failed to load MCP hub/server-mode routes: %s", e, exc_info=True)

    _sidecar_health_cache: dict = {"ts": 0.0, "payload": None, "ok": False}

    @app.get("/api/sidecar/health")
    async def api_sidecar_health():
        """Whether the local sidecar responds on ``GET /health`` (TASK 14 / R23), non-blocking + 1s TTL cache."""
        try:
            now = time.monotonic()
            if (now - float(_sidecar_health_cache["ts"])) < 1.0 and _sidecar_health_cache["payload"] is not None:
                cached_ok = bool(_sidecar_health_cache["ok"])
                return JSONResponse(_sidecar_health_cache["payload"], status_code=200 if cached_ok else 503)

            from distr.core.agent.tools.input.sidecar_http import sidecar_base_url, sidecar_health

            base = sidecar_base_url()
            body = await asyncio.to_thread(sidecar_health, 1.0)
            if body is None:
                payload = {"ok": False, "base_url": base, "sidecar_ok": False}
                _sidecar_health_cache.update(ts=now, payload=payload, ok=False)
                return JSONResponse(payload, status_code=503)
            out: dict = {"ok": True, "base_url": base, "sidecar_ok": True}
            for k, v in body.items():
                if k != "ok":
                    out[k] = v
            _sidecar_health_cache.update(ts=now, payload=out, ok=True)
            return JSONResponse(out)
        except Exception as e:
            logger.warning("api_sidecar_health failed: %s", e)
            return JSONResponse({"ok": False, "error": str(e)}, status_code=500)

    # Standalone pages — each has its own template directory
    @app.get("/actions/", response_class=HTMLResponse)
    async def actions_page(request: Request):
        return page_templates.TemplateResponse(request, "actions/actions.html", _template_context(request, "/actions"))

    @app.get("/actions", response_class=HTMLResponse)
    async def actions_redirect():
        return RedirectResponse(url="/actions/", status_code=302)

    @app.get("/snippets/", response_class=HTMLResponse)
    async def snippets_page(request: Request):
        return page_templates.TemplateResponse(request, "snippets/snippets.html", _template_context(request, "/snippets"))

    @app.get("/snippets", response_class=HTMLResponse)
    async def snippets_redirect():
        return RedirectResponse(url="/snippets/", status_code=302)

    @app.get("/skills/", response_class=HTMLResponse)
    async def skills_page(request: Request):
        return page_templates.TemplateResponse(request, "skills/skills.html", _template_context(request, "/skills"))

    @app.get("/skills", response_class=HTMLResponse)
    async def skills_redirect():
        return RedirectResponse(url="/skills/", status_code=302)

    # Projects API — list projects for push dropdown (non-blocking read-only mmap pool)
    @app.get("/api/projects")
    async def get_projects():
        def _query_projects():
            from distr.core.db import get_readonly_session
            from distr.core.db.projects import Project

            with get_readonly_session() as session:
                projects = session.query(Project).filter(Project.deleted_at.is_(None)).all()
                return [
                    {"name": p.name, "path": p.folder_location}
                    for p in projects
                    if (p.folder_location or "").strip()
                ]

        try:
            return await asyncio.to_thread(_query_projects)
        except Exception:
            return []

    # Skills API — serve the skills registry
    def _resolve_skill_directory(skill_id: str):
        from distr.core.skills.catalog import registry_entry_for

        skills_root = project_root / "skills"
        entry = registry_entry_for(skill_id)
        if entry:
            raw_path = str(entry.get("path") or "").strip()
            if raw_path:
                candidate = project_root / raw_path if "/" in raw_path else skills_root / raw_path
                if candidate.exists() and candidate.is_dir():
                    return candidate
        candidate = skills_root / skill_id
        if candidate.exists() and candidate.is_dir():
            return candidate
        return None

    @app.get("/api/skills")
    async def get_skills_registry():
        from distr.core.skills.catalog import load_registry

        return [dict(row) for row in load_registry()]

    @app.get("/api/skills/{skill_id}")
    async def get_skill_detail(skill_id: str):
        from distr.core.skills.catalog import skill_file_for_id

        skill_file = skill_file_for_id(skill_id)
        if not skill_file:
            raise HTTPException(status_code=404, detail="Skill not found")
        content = skill_file.read_text(encoding="utf-8", errors="replace")
        return {"id": skill_id, "content": content}

    @app.post("/api/skills/{skill_id}/spoken-overview")
    async def skill_spoken_overview(skill_id: str):
        """LLM overview of a skill (subagent-style) plus TTS audio as base64 MP3 for the Skills UI."""
        import asyncio
        import base64

        from distr.core.skills.catalog import skill_file_for_id

        skill_file = skill_file_for_id(skill_id)
        if not skill_file:
            raise HTTPException(status_code=404, detail="Skill not found")

        raw = skill_file.read_text(encoding="utf-8", errors="replace")
        body = raw
        if body.startswith("---"):
            end = body.find("---", 3)
            if end > 0:
                body = body[end + 3 :].strip()
        if len(body) > 14000:
            body = body[:14000] + "\n\n[Document truncated for overview.]"

        from distr.core.settings import load_settings_from_db
        from distr.core.llm_factory import create_stream
        from distr.gui.web.routes.settings.projects import _resolve_terminal_overview_llm
        from distr.core.audio.tts_handler import generate_tts_audio, wav_to_mp3

        settings = load_settings_from_db()
        provider, model = _resolve_terminal_overview_llm(settings)

        system_prompt = (
            "You are a subagent that explains Pi CLI skills (markdown SKILL.md documents) to a developer. "
            "Your reply will be read aloud by text-to-speech and shown on screen.\n\n"
            "Rules:\n"
            "- Plain English only. No markdown, no headings, no bullet characters, no numbered lists, no code fences.\n"
            "- Do not read URLs, file paths, or YAML literally; describe ideas in words.\n"
            "- Cover what the skill helps with, when to use it, and what outcome to expect.\n"
            "- Four to eight sentences. Warm, concise, confident.\n"
        )
        llm_messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": f"Skill id: {skill_id}\n\nSkill document:\n{body}"},
        ]

        def _generate_overview() -> str:
            parts = []
            try:
                for token in create_stream(provider, model, llm_messages, settings):
                    parts.append(token)
                return "".join(parts).strip()
            except Exception as exc:
                logger.error("Skill overview LLM failed: %s", exc, exc_info=True)
                raise

        try:
            overview = await asyncio.get_running_loop().run_in_executor(None, _generate_overview)
        except Exception as exc:
            from distr.core.llm_errors import format_model_error

            raise HTTPException(
                status_code=500,
                detail=format_model_error(
                    exc,
                    provider=provider,
                    model=model,
                    operation="generate a skill overview",
                ),
            )

        if not overview:
            raise HTTPException(status_code=500, detail="Overview was empty.")

        speed = float(settings.get("playback_speed") or 1.0)
        speed = max(0.5, min(2.0, speed))

        try:
            wav_path = await asyncio.wait_for(
                asyncio.to_thread(generate_tts_audio, overview, None, None, speed),
                timeout=30.0,
            )
        except asyncio.TimeoutError:
            logger.warning("Skill overview TTS timed out after 30s — returning text-only response")
            return JSONResponse({"overview": overview, "audio_base64": None, "audio_type": "mp3"})
        except Exception as exc:
            logger.error("Skill overview TTS failed: %s", exc, exc_info=True)
            raise HTTPException(status_code=500, detail="Could not synthesize speech for the overview.")

        from pathlib import Path as Pth

        mp3_path = Pth(wav_path).with_suffix(".mp3")
        await asyncio.wait_for(
            asyncio.to_thread(wav_to_mp3, wav_path, str(mp3_path)),
            timeout=15.0,
        )
        if not mp3_path.exists():
            raise HTTPException(status_code=500, detail="MP3 conversion failed.")

        mp3_bytes = mp3_path.read_bytes()
        b64 = base64.standard_b64encode(mp3_bytes).decode("ascii")
        return {"overview": overview, "audio_mp3_base64": b64}

    @app.post("/api/skills/{skill_id}/push")
    async def push_skill_to_project(skill_id: str, request: Request):
        """Push a skill to a project's CLI command directory."""
        body = await request.json()
        project_path = body.get("project_path", ".")
        instructions = body.get("instructions", "")
        # Web UI and API: install to Pi CLI only (.pi/skills).
        target = "pi"
        target_dir_name = ".pi/skills"

        from distr.core.skills.catalog import registry_entry_for
        from distr.core.workflow.skill_provision import push_skill_to_project as provision_skill_to_project

        registry_row = registry_entry_for(skill_id)
        if not registry_row:
            raise HTTPException(status_code=404, detail=f"Skill '{skill_id}' not found")
        skill_name = str(registry_row.get("name") or skill_id)

        # Resolve project path
        from pathlib import Path as P
        project = P(project_path).resolve()
        if not project.exists():
            project.mkdir(parents=True, exist_ok=True)

        dest = provision_skill_to_project(skill_id=skill_id, project_folder=str(project), backend_id=target)
        if not dest:
            raise HTTPException(status_code=404, detail=f"Skill '{skill_id}' could not be provisioned")
        dest_file = P(dest)
        dest_skill_dir = dest_file.parent
        actual_skill_id = dest_skill_dir.name
        pushed_files = [str(dest_file)]

        for subdir_name in ["scripts", "references", "reference"]:
            dest_subdir = dest_skill_dir / subdir_name
            if dest_subdir.exists() and dest_subdir.is_dir():
                pushed_files.append(str(dest_subdir))

        from distr.core.pi_skill_push_files import USER_INTENT_FILENAME, write_pi_skill_user_intent

        intent_path = write_pi_skill_user_intent(dest_skill_dir, actual_skill_id, instructions)
        if intent_path:
            pushed_files.append(str(intent_path))

        msg = (
            f"Pushed '{skill_name}' into {target_dir_name}/{actual_skill_id}/ on disk — "
            f"Pi will load SKILL.md when you open that project (CLI does not need to be running). "
            f"Run: /skill:{actual_skill_id}"
        )
        if intent_path:
            msg += f" Your ‘Use this skill to’ notes are in {USER_INTENT_FILENAME} beside SKILL.md."

        return {
            "success": True,
            "skill_id": actual_skill_id,
            "skill_name": skill_name,
            "target": target,
            "source": registry_row.get("source") or "local",
            "destination": str(dest_file),
            "user_intent_file": str(intent_path) if intent_path else None,
            "files": pushed_files,
            "message": msg,
        }

    # ── Skill Creator / Editor ────────────────────────────────────
    @app.post("/api/skills/create")
    async def create_skill(request: Request):
        """Create a new skill from the web UI."""
        import json as _json
        import re
        body = await request.json()
        name = (body.get("name") or "").strip()
        description = (body.get("description") or "").strip()
        content = (body.get("content") or "").strip()

        if not name:
            raise HTTPException(status_code=400, detail="Skill name is required")
        if not content:
            raise HTTPException(status_code=400, detail="Skill content is required")

        # Generate ID from name: lowercase, spaces→dashes, remove special chars
        skill_id = re.sub(r"[^a-z0-9-]", "", name.lower().replace(" ", "-"))
        if not skill_id:
            raise HTTPException(status_code=400, detail="Could not derive skill ID from name")

        skills_root = project_root / "skills"
        skill_dir = skills_root / skill_id
        if skill_dir.exists():
            raise HTTPException(status_code=409, detail=f"Skill '{skill_id}' already exists")

        # Build frontmatter
        frontmatter = f"---\nname: {name}\ndescription: \"{description}\"\n---\n\n{content}"

        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(frontmatter, encoding="utf-8")

        # Update registry
        registry_file = skills_root / "skills_registry.json"
        if registry_file.exists():
            registry = _json.loads(registry_file.read_text())
        else:
            registry = []

        registry.append({
            "id": skill_id,
            "name": name,
            "description": description,
            "path": skill_id,
            "source": "local",
            "editable": True,
        })
        registry_file.write_text(_json.dumps(registry, indent=2), encoding="utf-8")
        try:
            from distr.core.skills.catalog import load_registry

            load_registry.cache_clear()
        except Exception:
            pass

        # Auto-push to pi skills
        pi_skills_dir = project_root / ".pi" / "skills" / skill_id
        pi_skills_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(skill_dir / "SKILL.md", pi_skills_dir / "SKILL.md")

        return {
            "success": True,
            "skill_id": skill_id,
            "skill_name": name,
            "message": f"Created skill '{name}' ({skill_id}). Available as /skill:{skill_id}"
        }

    @app.put("/api/skills/{skill_id}/save")
    async def save_skill(skill_id: str, request: Request):
        """Save/update an existing skill from the web UI."""
        import json as _json
        body = await request.json()
        name = (body.get("name") or "").strip()
        description = (body.get("description") or "").strip()
        content = (body.get("content") or "").strip()

        skills_root = project_root / "skills"
        skill_dir = skills_root / skill_id
        if not skill_dir.exists() or not skill_dir.is_dir():
            from distr.core.skills.catalog import registry_entry_for

            row = registry_entry_for(skill_id)
            if row and str(row.get("source") or "").lower() == "ecc_vendor":
                raise HTTPException(status_code=409, detail="Vendored ECC skills are read-only. Create a local copy before editing.")
            raise HTTPException(status_code=404, detail=f"Skill '{skill_id}' not found")

        if name or description or content:
            # Rebuild frontmatter (preserve existing if fields are empty)
            existing = ""
            skill_file = skill_dir / "SKILL.md"
            if skill_file.exists():
                existing = skill_file.read_text(encoding="utf-8")

            if name:
                # Update name in registry
                frontmatter = f"---\nname: {name}\ndescription: \"{description}\"\n---\n\n{content}"
                skill_file.write_text(frontmatter, encoding="utf-8")

                # Update registry entry
                registry_file = skills_root / "skills_registry.json"
                if registry_file.exists():
                    registry = _json.loads(registry_file.read_text())
                    for entry in registry:
                        if entry.get("id") == skill_id:
                            entry["name"] = name
                            entry["description"] = description or entry.get("description", "")
                            break
                    registry_file.write_text(_json.dumps(registry, indent=2), encoding="utf-8")
                    try:
                        from distr.core.skills.catalog import load_registry

                        load_registry.cache_clear()
                    except Exception:
                        pass

        # Auto-push to pi skills
        pi_skills_dir = project_root / ".pi" / "skills" / skill_id
        pi_skills_dir.mkdir(parents=True, exist_ok=True)
        skill_file = skill_dir / "SKILL.md"
        if skill_file.exists():
            shutil.copy2(skill_file, pi_skills_dir / "SKILL.md")

        return {
            "success": True,
            "skill_id": skill_id,
            "message": f"Saved skill '{skill_id}'"
        }

    @app.delete("/api/skills/{skill_id}")
    async def delete_skill(skill_id: str):
        """Delete a skill (user-created skills only)."""
        import shutil as _shutil
        skills_root = project_root / "skills"
        skill_dir = skills_root / skill_id
        if not skill_dir.exists():
            from distr.core.skills.catalog import registry_entry_for

            row = registry_entry_for(skill_id)
            if row and str(row.get("source") or "").lower() == "ecc_vendor":
                raise HTTPException(status_code=409, detail="Vendored ECC skills are read-only and cannot be deleted here.")
            raise HTTPException(status_code=404, detail=f"Skill '{skill_id}' not found")

        _shutil.rmtree(skill_dir)

        # Remove from registry
        registry_file = skills_root / "skills_registry.json"
        if registry_file.exists():
            registry = __import__("json").loads(registry_file.read_text())
            registry = [e for e in registry if e.get("id") != skill_id]
            registry_file.write_text(__import__("json").dumps(registry, indent=2), encoding="utf-8")
        try:
            from distr.core.skills.catalog import load_registry

            load_registry.cache_clear()
        except Exception:
            pass

        return {"success": True, "message": f"Deleted skill '{skill_id}'"}

    @app.get("/projects/", response_class=HTMLResponse)
    async def projects_page(request: Request):
        return RedirectResponse(url="/development/", status_code=302)

    @app.get("/projects", response_class=HTMLResponse)
    async def projects_redirect():
        return RedirectResponse(url="/development/", status_code=302)

    @app.get("/development/", response_class=HTMLResponse)
    async def development_page(request: Request):
        return page_templates.TemplateResponse(
            request,
            "workflows/studio.html",
            _template_context(request, "/development"),
        )

    @app.get("/development", response_class=HTMLResponse)
    async def development_redirect():
        return RedirectResponse(url="/development/", status_code=302)

    @app.get("/development/{development_path:path}", response_class=HTMLResponse)
    async def development_deep_link(request: Request, development_path: str):
        return page_templates.TemplateResponse(
            request,
            "workflows/studio.html",
            _template_context(request, "/development"),
        )

    @app.get("/calendar/", response_class=HTMLResponse)
    async def calendar_page(request: Request):
        return page_templates.TemplateResponse(
            request,
            "workflows/studio.html",
            _template_context(request, "/calendar"),
        )

    @app.get("/calendar", response_class=HTMLResponse)
    async def calendar_redirect():
        return RedirectResponse(url="/calendar/", status_code=302)

    @app.get("/workflows/", response_class=HTMLResponse)
    async def workflows_page(request: Request):
        return page_templates.TemplateResponse(request, "workflows/studio.html", _template_context(request, "/workflows"))

    @app.get("/workflows", response_class=HTMLResponse)
    async def workflows_redirect():
        return RedirectResponse(url="/workflows/", status_code=302)

    @app.get("/intake/", response_class=HTMLResponse)
    async def intake_legacy_redirect():
        return RedirectResponse(url="/development/incoming/", status_code=302)

    @app.get("/intake", response_class=HTMLResponse)
    async def intake_redirect():
        return RedirectResponse(url="/development/incoming/", status_code=302)

    def _legacy_ticket_destination(request: Request) -> str:
        """Keep old bookmarks working while retiring the duplicate Tickets UI."""
        source = (request.query_params.get("source") or "database").strip().lower()
        board_id = (request.query_params.get("board_id") or "").strip()
        ticket_id = (request.query_params.get("ticket_id") or "").strip()
        if not board_id and ticket_id.isdigit():
            try:
                from distr.core.db import get_session
                from distr.core.db.kanban import KanbanLane, KanbanTicket

                with get_session() as session:
                    row = (
                        session.query(KanbanLane.board_id)
                        .join(KanbanTicket, KanbanTicket.lane_id == KanbanLane.id)
                        .filter(KanbanTicket.id == int(ticket_id))
                        .first()
                    )
                    board_id = str(row[0]) if row else ""
            except Exception:
                logger.debug("Could not resolve legacy ticket deep link", exc_info=True)
        if board_id:
            provider = source if source in {"jira", "trello"} else "decisions"
            suffix = f"?ticket_id={ticket_id}" if ticket_id.isdigit() else ""
            if request.query_params.get("view") == "list":
                suffix += ("&" if suffix else "?") + "view=list"
            return f"/development/boards/{provider}/{board_id}/kanban/{suffix}"
        return "/development/"

    # The standalone Tickets page has been folded into Development. Preserve
    # these routes only as compatibility redirects for old bookmarks and tools.
    @app.get("/tickets/", response_class=HTMLResponse)
    async def tickets_page(request: Request):
        return RedirectResponse(url=_legacy_ticket_destination(request), status_code=302)

    @app.get("/tickets", response_class=HTMLResponse)
    async def tickets_redirect(request: Request):
        return RedirectResponse(url=_legacy_ticket_destination(request), status_code=302)

    # /kanban was retired (apiaudit 22 Oct 2026): 410 Gone with a pointer, no silent redirect.
    @app.get("/kanban/")
    @app.get("/kanban")
    async def kanban_legacy_gone(request: Request):
        return JSONResponse(
            status_code=410,
            content={"detail": "/kanban is retired; ticket boards live under Development",
                     "replacement": _legacy_ticket_destination(request)},
        )

    try:
        from distr.gui.web.routes.kanban import create_routes as create_kanban_routes
        kanban_router = create_kanban_routes()
        app.include_router(kanban_router, prefix="/api", tags=["kanban"])
        logger.info("Ticket Board API routes mounted at /api")
    except Exception as e:
        logger.error("Failed to load Ticket Board routes: %s", e, exc_info=True)

    def _legacy_automation_destination(request: Request) -> str:
        """Fold the standalone Automations page into the Development surface."""
        from urllib.parse import quote

        automation = (request.query_params.get("automation") or "").strip()
        dest = "/development/automations/"
        if automation:
            dest += f"?automation={quote(automation, safe='')}"
        return dest

    # The standalone Automations page has been folded into Development. Preserve
    # these routes only as compatibility redirects for old bookmarks and tools.
    @app.get("/automations/", response_class=HTMLResponse)
    async def automations_page(request: Request):
        return RedirectResponse(url=_legacy_automation_destination(request), status_code=302)

    @app.get("/automations", response_class=HTMLResponse)
    async def automations_redirect(request: Request):
        return RedirectResponse(url=_legacy_automation_destination(request), status_code=302)

    try:
        from distr.gui.web.routes.automations import create_routes as create_automation_routes
        automation_router = create_automation_routes()
        app.include_router(automation_router, prefix="/api", tags=["automations"])
        logger.info("Automation API routes mounted at /api")
    except Exception as e:
        logger.error("Failed to load Automation routes: %s", e, exc_info=True)

    try:
        from distr.gui.web.routes.schedule_blocks import create_routes as create_schedule_block_routes
        schedule_block_router = create_schedule_block_routes()
        app.include_router(schedule_block_router, prefix="/api", tags=["schedule_blocks"])
        logger.info("Schedule block API routes mounted at /api")
    except Exception as e:
        logger.error("Failed to load Schedule block routes: %s", e, exc_info=True)

    @app.get("/docs/", response_class=HTMLResponse)
    async def docs_page(request: Request):
        return page_templates.TemplateResponse(request, "docs/docs.html", _template_context(request, "/docs"))

    @app.get("/docs", response_class=HTMLResponse)
    async def docs_redirect():
        return RedirectResponse(url="/docs/", status_code=302)

    @app.get("/")
    async def root_redirect():
        return RedirectResponse(url="/settings", status_code=302)

    # Health check endpoint
    @app.get("/health")
    async def health_check():
        return {
            "status": "ok",
            "services": ["flow", "board", "settings", "agents"],
            "pid": os.getpid(),
        }
    
    # Cancel any workflow runs left open from a previous session (crash/restart).
    # Must run before any workflow operations so orphaned runs don't block new pushes.

    @app.on_event("startup")
    async def _warm_incoming_proposals_cache():
        """Fill the process-level Incoming proposals cache so the first Cmd+R is warm."""
        import asyncio

        async def warm():
            try:
                from distr.core.incoming.proposals import list_incoming_proposals
                await asyncio.to_thread(list_incoming_proposals, force=True)
            except Exception:
                logger.warning("Incoming proposals cache warm failed", exc_info=True)

        asyncio.create_task(warm())

    @app.on_event("startup")
    async def _load_reports_disk_cache():
        """Hydrate the Reports period snapshot cache so the first open after restart is warm."""
        import asyncio

        async def load():
            try:
                from distr.core.reports.month import load_report_disk_cache
                await asyncio.to_thread(load_report_disk_cache)
            except Exception:
                logger.warning("Reports disk cache load failed", exc_info=True)

        asyncio.create_task(load())

    @app.on_event("startup")
    async def _reconcile_stale_owners_on_startup():
        import asyncio

        async def loop():
            from distr.core.stale_owner_reconcile import reconcile_interval_seconds, reconcile_stale_owners

            # Resume recovery owns startup. The reconciler runs after it, from
            # the workflow recovery hook, so resumable runs are not cancelled first.
            while True:
                await asyncio.sleep(reconcile_interval_seconds())
                try:
                    await asyncio.to_thread(reconcile_stale_owners, reason="periodic")
                except Exception:
                    logger.warning("Periodic stale-owner reconcile failed", exc_info=True)

        app.state.stale_owner_reconcile_task = asyncio.create_task(loop())

    @app.on_event("startup")
    async def _cancel_orphaned_workflow_runs():
        import asyncio

        try:
            from distr.core.workflow.dispatcher import _cleanup_orphaned_runs_on_startup
            from distr.core.workflow.dispatcher.recovery import (
                mark_startup_cleanup_ran,
                startup_cleanup_already_ran,
            )
            from distr.core.workflow.interactions import recover_interrupted_checkpoint_decisions

            from distr.core.workflow.dispatcher.recovery import live_workflow_workers_present

            if startup_cleanup_already_ran():
                pass
            elif live_workflow_workers_present():
                logger.info("Skipping restart recovery: workflow workers are still alive.")
            else:
                _cleanup_orphaned_runs_on_startup()
                mark_startup_cleanup_ran()
            unconfirmed, checkpoint_steps = recover_interrupted_checkpoint_decisions()
            from distr.core.workflow.dispatcher import _auto_resume_interrupted_runs
            _auto_resume_interrupted_runs(unconfirmed_checkpoint_steps=unconfirmed, checkpoint_steps=checkpoint_steps)
            from distr.core.resume_recovery import finalize_declined_resumes, recover_and_resume_on_startup
            from distr.core.stale_owner_reconcile import reconcile_stale_owners

            # Thread, swarm, job, and automation resume. Workflow runs were
            # already handled by dispatcher recovery above.
            recover_and_resume_on_startup(include_workflows=False)
            finalize_declined_resumes()
            reconcile_stale_owners(reason="startup")
            from distr.core.workflow.queued_submissions import recover_completed_followups
            asyncio.create_task(asyncio.to_thread(recover_completed_followups))
        except Exception as e:
            logger.warning("Orphaned workflow run cleanup could not run: %s", e)

    @app.on_event("startup")
    async def _schedule_worker_health_checks():
        import asyncio
        from distr.core.workflow.run_health import HEARTBEAT_CHECK_SECONDS, check_worker_heartbeats

        async def monitor():
            while True:
                await asyncio.sleep(HEARTBEAT_CHECK_SECONDS)
                try:
                    await asyncio.to_thread(check_worker_heartbeats)
                except Exception:
                    logger.warning("Worker heartbeat check failed", exc_info=True)
                try:
                    from distr.core.settings import load_settings_from_db
                    if load_settings_from_db().get("incoming_proposals_auto_accept") is True:
                        from distr.core.incoming.proposals import run_auto_accept_cycle
                        await asyncio.to_thread(run_auto_accept_cycle)
                except Exception:
                    logger.warning("Automatic proposal intake failed; pending proposals retained", exc_info=True)
        app.state.worker_health_task = asyncio.create_task(monitor())

    @app.on_event("shutdown")
    async def _finalize_open_executions_on_shutdown():
        import asyncio

        task = getattr(app.state, "stale_owner_reconcile_task", None)
        if task:
            task.cancel()
        try:
            from distr.core.stale_owner_reconcile import finalize_open_executions_on_exit

            await asyncio.to_thread(finalize_open_executions_on_exit)
        except Exception:
            logger.warning("Shutdown execution finalize failed", exc_info=True)

    @app.on_event("shutdown")
    async def _stop_worker_health_checks():
        import asyncio
        task = getattr(app.state, "worker_health_task", None)
        if task:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    @app.on_event("startup")
    async def _schedule_background_maintenance():
        """Run bounded database maintenance without blocking the web UI loop."""
        try:
            import asyncio
            from distr.core.orchestrator_memory import run_weekly_machine_activity_compaction
            from distr.core.storage_maintenance import run_storage_maintenance
            from distr.core.kanban.whatsapp_binding_integrity import audit_and_repair_whatsapp_bindings

            async def _run():
                try:
                    await asyncio.to_thread(run_weekly_machine_activity_compaction)
                except Exception as exc:
                    logger.debug("Orchestrator machine activity compaction skipped: %s", exc)
                try:
                    await asyncio.to_thread(run_storage_maintenance)
                except Exception as exc:
                    logger.warning("Storage maintenance failed safely: %s", exc)
                try:
                    report = await asyncio.to_thread(audit_and_repair_whatsapp_bindings)
                    if any(report.values()):
                        logger.info("WhatsApp binding integrity: %s", report)
                except Exception as exc:
                    logger.warning("WhatsApp binding integrity repair failed safely: %s", exc)

            app.state.background_maintenance_task = asyncio.create_task(
                _run()
            )
        except Exception as e:
            logger.debug("Background maintenance could not be scheduled: %s", e)

    @app.on_event("startup")
    async def _schedule_tensology_heartbeat():
        """Keep the local DecisionsAI and Tensology connection live."""
        import asyncio

        app.state.tensology_heartbeat_task = asyncio.create_task(
            _tensology_heartbeat_loop()
        )
        from distr.core.tensology_stream import run_tensology_ticket_stream

        # Pushed ticket events over an outbound websocket (replaces the ticket poll).
        app.state.tensology_ticket_stream_task = asyncio.create_task(
            run_tensology_ticket_stream()
        )

    @app.on_event("startup")
    async def _bind_unified_server_loop():
        """Expose the uvicorn asyncio loop for in-process terminal spawns."""
        import asyncio

        server = getattr(app.state, "unified_gui_server", None) or get_unified_server()
        if server is not None:
            server.asyncio_loop = asyncio.get_running_loop()
            logger.info("Unified GUI server asyncio loop bound for in-process terminals")

    @app.on_event("startup")
    async def _bootstrap_workspace_org():
        try:
            from distr.core.workspace_memory.provision import bootstrap_org

            bootstrap_org()
        except Exception as e:
            logger.debug("Workspace org bootstrap skipped: %s", e)

    # Check model recommendations staleness on startup
    @app.on_event("startup")
    async def _check_model_recommendations():
        try:
            from distr.core.services.model_recommendations import (
                is_stale, refresh_recommendations, _refresh_running
            )
            if is_stale() and not _refresh_running:
                import threading
                threading.Thread(target=refresh_recommendations, daemon=True).start()
                logger.info("Model recommendations stale — background refresh started")
        except Exception as e:
            logger.warning("Could not check model recommendations: %s", e)

    @app.on_event("startup")
    async def _check_llm_benchmark_cache():
        try:
            from distr.core.services.llm_benchmark_service import (
                _refresh_running,
                is_benchmark_cache_stale,
                trigger_benchmark_refresh,
            )
            if is_benchmark_cache_stale() and not _refresh_running:
                trigger_benchmark_refresh(force=True)
                logger.info("LLM benchmark cache stale — background refresh started")
        except Exception as e:
            logger.warning("Could not check LLM benchmark cache: %s", e)

    @app.on_event("startup")
    async def _select_free_auto_development_model():
        """Resolve Auto to a concrete free leaderboard model for this launch."""
        try:
            import asyncio
            from distr.core.project_cli_backends.policy_manager import (
                refresh_global_auto_model_policy,
            )

            selected = await asyncio.to_thread(refresh_global_auto_model_policy)
            primary = selected.get("primary") or {}
            fallback = selected.get("fallback") or {}
            logger.info(
                "Development Auto selected free model %s/%s with fallback %s/%s",
                primary.get("model_provider"),
                primary.get("model"),
                fallback.get("model_provider"),
                fallback.get("model"),
            )
        except Exception as e:
            logger.warning("Could not refresh the free Development Auto route: %s", e)

    return app


class UnifiedGuiServer:
    """
    Manages the unified FastAPI server lifecycle in a separate thread.
    Started once when the app loads, stopped when the app shuts down.
    """
    def __init__(self, host: str = DEFAULT_HOST, port: Optional[int] = None):
        self.host = host
        configured_port = (os.environ.get("DECISIONS_WEB_PORT") or "").strip()
        if port is None and configured_port:
            try:
                candidate = int(configured_port)
                port = candidate if 1 <= candidate <= 65535 else None
            except ValueError:
                logger.warning("Ignoring invalid DECISIONS_WEB_PORT=%r", configured_port)
        self.port = int(port if port is not None else DEFAULT_PORT)
        self.app: Optional[FastAPI] = None
        self.server: Optional[uvicorn.Server] = None
        self.server_thread: Optional[threading.Thread] = None
        self.is_running = False
        self.asyncio_loop = None
    
    def _run_server_thread(self):
        """Run the server in a thread"""
        try:
            try:
                from distr.core.agent.services.rag.project import deactivate_all_projects

                deactivate_all_projects()
            except Exception as e:
                logger.warning("Startup project deactivation skipped: %s", e)
            logger.info("Creating unified GUI app...")
            self.app = create_app()
            self.app.state.unified_gui_server = self
            logger.info("App created, starting uvicorn on %s:%s", self.host, self.port)

            config = uvicorn.Config(
                self.app,
                host=self.host,
                port=self.port,
                log_level="warning",
                loop="asyncio",
            )
            self.server = uvicorn.Server(config)
            self.server.run()
        except Exception as e:
            logger.error("Unified GUI server thread error: %s", e, exc_info=True)
        finally:
            self.is_running = False
    
    def start(self):
        """Start the server in a separate thread"""
        global _unified_server
        
        if self.is_running and self.server_thread and self.server_thread.is_alive():
            logger.warning("Unified GUI server is already running")
            return
        
        # Clean up any existing thread first
        if self.server_thread and self.server_thread.is_alive():
            logger.warning("Stopping existing server before starting new one")
            self.stop()
            time.sleep(0.5)
        
        try:
            # A prior process can take a moment to release the configured port.
            # Prefer the stable control-deck URL rather than immediately moving
            # existing browser tabs to a silently different port.
            port_available = _web_port_available(self.host, self.port)
            for _ in range(12):
                if port_available:
                    break
                time.sleep(0.25)
                port_available = _web_port_available(self.host, self.port)
            if not port_available:
                # Port is in use, try next ports
                logger.warning(f"Port {self.port} is already in use, trying next port")
                self.port += 1
                for _ in range(5):
                    if _web_port_available(self.host, self.port):
                        logger.info(f"Using port {self.port} instead")
                        break
                    self.port += 1
                else:
                    logger.error("Could not find an available port")
                    self.is_running = False
                    return
            
            # Register singleton before the server thread starts so startup hooks can find it.
            global _unified_server
            _unified_server = self

            # Start server in a separate thread
            self.server_thread = threading.Thread(
                target=self._run_server_thread,
                daemon=True
            )
            self.server_thread.start()
            self.is_running = True
            os.environ["DECISIONS_WEB_PORT"] = str(self.port)
            os.environ["DECISIONS_API_BASE"] = f"http://{self.host}:{self.port}"
            
            # Wait a moment for the server to initialize
            time.sleep(0.5)
            
            logger.info("Unified GUI server started on %s:%s", self.host, self.port)
            
        except Exception as e:
            logger.error(f"Failed to start Unified GUI server: {e}")
            self.is_running = False
    
    def stop(self):
        """Stop the server thread"""
        global _unified_server
        
        if not self.is_running:
            return
        
        try:
            # Shut down uvicorn server gracefully
            if self.server:
                self.server.should_exit = True
            
            self.is_running = False
            
            # Wait for thread to finish (with timeout)
            if self.server_thread and self.server_thread.is_alive():
                self.server_thread.join(timeout=2.0)
                if self.server_thread.is_alive():
                    logger.warning("Unified GUI server thread didn't stop gracefully")
            
            _unified_server = None
            logger.info("Unified GUI server stopped")
        except Exception as e:
            logger.error(f"Error stopping Unified GUI server: {e}")
            self.is_running = False
    
    def get_url(self) -> str:
        """Get the base URL of the server"""
        return f"http://{self.host}:{self.port}"
    
    def get_flow_url(self) -> str:
        """Get the Flow Logic base URL"""
        return f"{self.get_url()}/flow"
    
    def get_board_url(self) -> str:
        """Get the Board base URL"""
        return f"{self.get_url()}/board"

    def get_settings_url(self) -> str:
        """Get the Settings base URL"""
        return f"{self.get_url()}/settings"

    def get_chat_url(self) -> str:
        """Get the Agents base URL."""
        return f"{self.get_url()}/agents/"

    def is_ready(self) -> bool:
        """Check if the server is running and ready by attempting to connect"""
        if not self.is_running or self.server_thread is None:
            return False
        
        # Check if thread is still alive
        if not self.server_thread.is_alive():
            self.is_running = False
            return False
        
        # Verify with HTTP request
        try:
            url = f"http://{self.host}:{self.port}/health"
            response = requests.get(url, timeout=0.5)
            return response.status_code == 200
        except Exception:
            return False
