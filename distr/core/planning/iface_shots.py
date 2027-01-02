"""Page screenshots and pinned map positions for the Interfaces map.

Images and layout JSON live in the linked project's planning/ folder (the same
folder as the plan documents). Older captures in /.planning/ are still read.
When the project's startup terminals are up and they published a local web
address, a missing or stale page is captured from that local URL. If no local
address is available, the project's production host is used when one is known.
A Python or desktop project with no local or production URL is left alone.
This does not scan the project tree and does not crawl any host the project
did not already publish or that is not the project's own production host.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

_SCREEN = re.compile(r"^[A-Za-z][\w-]{0,63}$")
_ROUTE = re.compile(r"^/[A-Za-z0-9._~/-]*$")
_URL = re.compile(r"https?://[^\s\"'<>]+")
_HOST = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")
_IMAGE = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
_FRONT = ("frontend", "vite", "ng serve", "npm run dev", "yarn dev", "pnpm dev", "bun dev", "next dev")
_BACK = ("backend", "runserver", "uvicorn", "gunicorn", "manage.py", "django", "flask", "fastapi")
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
_LAYOUT_FILE = "iface-layout.json"
_CAPTURE_CONFIG_FILE = "capture-config.json"
_PARAM_TOKEN = re.compile(r"<(?:\w+:)?(\w+)>|\{(\w+)(?::[^}]+)?\}|:(\w+)")
_SECRET_FIELD_NAMES = {
    "password", "passwd", "secret", "token", "access_token", "refresh_token",
    "cookie", "cookies", "authorization", "api_key", "apikey", "bearer", "session_id",
}
# Decisions serves itself here, so its own plan can be captured without a terminal.
_SELF_APP_URL = "http://127.0.0.1:8765"
_SELF_ROOT = Path(__file__).resolve().parents[3]
# A page that could not be captured is not retried on every plan open.
_ATTEMPT_FILE = Path.home() / ".decisions" / "cache" / "plan-shot-attempts.json"
_RETRY_SECONDS = 24 * 60 * 60

TERMINALS_DOWN = (
    "Images cannot be fetched because the terminals are down. "
    "If they were up, this could show the frontend and the backend."
)
NO_WEB = (
    "The terminals are up, but this project did not publish a web address. "
    "A Python or desktop interface has no page to capture."
)


def concrete_route(route: str) -> str:
    """A path this process may open. Empty when the route is not a concrete local page."""
    value = str(route or "").strip()
    if not _ROUTE.fullmatch(value) or ".." in value:
        return ""
    return value


def normalize_param_route(route: str) -> str:
    """Normalize Django/FastAPI/Express parameterized routes to `:param` form."""
    text = str(route or "").strip().split("?", 1)[0].split("#", 1)[0]
    if not text:
        return ""
    text = _PARAM_TOKEN.sub(lambda m: ":" + (m.group(1) or m.group(2) or m.group(3)), text)
    if not text.startswith("/"):
        text = "/" + text
    text = re.sub(r"/{2,}", "/", text)
    return "/" if text == "/" else text.rstrip("/")


def resolve_concrete_route(
    route: str,
    *,
    sample_params: dict[str, str] | None = None,
    harvested_routes: dict[str, str] | None = None,
) -> str:
    """Resolve a static or parameterized route to a concrete local path."""
    raw = str(route or "").strip()
    if not raw:
        return ""
    direct = concrete_route(raw)
    if direct:
        return direct
    norm = normalize_param_route(raw)
    if not norm:
        return ""
    if ":" not in norm:
        return concrete_route(norm)
    harvested = harvested_routes if isinstance(harvested_routes, dict) else {}
    for key in (norm, raw):
        hit = harvested.get(key)
        if hit and concrete_route(str(hit)):
            return concrete_route(str(hit))
    params = sample_params if isinstance(sample_params, dict) else {}
    if not params:
        return ""

    def _sub(match: re.Match) -> str:
        name = match.group(1) or match.group(2) or match.group(3) or ""
        if name in params and str(params[name]).strip():
            return str(params[name]).strip()
        if name.endswith("_id") and "id" in params and str(params["id"]).strip():
            return str(params["id"]).strip()
        if name in {"pk", "id"}:
            alt = "id" if name == "pk" else "pk"
            if alt in params and str(params[alt]).strip():
                return str(params[alt]).strip()
        return match.group(0)

    resolved = _PARAM_TOKEN.sub(_sub, norm)
    if ":" in resolved:
        return ""
    return concrete_route(resolved)


def _param_route_matches(pattern: str, concrete: str) -> bool:
    left = [p for p in normalize_param_route(pattern).split("/") if p]
    right = [p for p in normalize_param_route(concrete).split("/") if p]
    if len(left) != len(right):
        return False
    for pat, val in zip(left, right):
        if pat.startswith(":"):
            if not val or ".." in val:
                return False
            continue
        if pat != val:
            return False
    return True


def harvest_concrete_links(
    hrefs: list[str] | tuple[str, ...],
    parameterized_routes: list[str] | tuple[str, ...],
    *,
    static_routes: set[str] | None = None,
) -> dict[str, str]:
    """Match concrete hrefs observed on a list/index page to parameterized routes."""
    patterns = [normalize_param_route(r) for r in parameterized_routes if ":" in normalize_param_route(r)]
    if not patterns:
        return {}
    reserved = {normalize_param_route(r) for r in (static_routes or set()) if r}
    found: dict[str, str] = {}
    for raw in hrefs or []:
        text = str(raw or "").strip()
        if not text:
            continue
        parsed = urlparse(text)
        if parsed.scheme and parsed.scheme not in {"http", "https"}:
            continue
        path = concrete_route(parsed.path or "")
        if not path or path == "/" or path in reserved:
            continue
        norm_path = normalize_param_route(path)
        if norm_path in reserved:
            continue
        for pat in patterns:
            if pat in found:
                continue
            if _param_route_matches(pat, norm_path):
                found[pat] = norm_path
    return found


def _capture_config_file(folder: str, root_path: str = "") -> Path:
    return _planning_dir(folder, root_path) / _CAPTURE_CONFIG_FILE


def _strip_secrets(obj: Any) -> Any:
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            if str(k).lower() in _SECRET_FIELD_NAMES:
                continue
            cleaned[str(k)] = _strip_secrets(v)
        return cleaned
    if isinstance(obj, list):
        return [_strip_secrets(item) for item in obj]
    return obj


def sanitize_capture_config(payload: dict | None) -> dict:
    """Return a repo-safe capture config with all secrets stripped."""
    data = payload if isinstance(payload, dict) else {}
    personas: list[dict] = []
    for raw in (data.get("personas") or [])[:12]:
        if not isinstance(raw, dict):
            continue
        name = re.sub(r"[^A-Za-z0-9 _.-]", "", str(raw.get("name") or "")).strip()[:48]
        if not name:
            continue
        has_creds = bool(
            raw.get("has_credentials")
            or any(str(k).lower() in _SECRET_FIELD_NAMES and raw.get(k) for k in raw)
            or (isinstance(raw.get("headers"), dict) and any(str(k).lower() in _SECRET_FIELD_NAMES for k in raw["headers"]))
        )
        safe_headers = {}
        if isinstance(raw.get("headers"), dict):
            for hk, hv in raw["headers"].items():
                if str(hk).lower() in _SECRET_FIELD_NAMES:
                    continue
                if isinstance(hv, str) and len(hv) <= 200:
                    safe_headers[str(hk)[:64]] = hv
        persona = {
            "name": name,
            "role": str(raw.get("role") or "user")[:32],
            "auth_zone": str(raw.get("auth_zone") or "workspace")[:24],
            "login_route": concrete_route(str(raw.get("login_route") or "")) if raw.get("login_route") else "",
            "has_credentials": has_creds,
        }
        if safe_headers:
            persona["headers"] = safe_headers
        personas.append(persona)
    sample_params: dict[str, str] = {}
    if isinstance(data.get("sample_params"), dict):
        for k, v in list(data["sample_params"].items())[:64]:
            key = re.sub(r"[^A-Za-z0-9_]", "", str(k or ""))[:48]
            val = str(v or "").strip()[:120]
            if key and val and ".." not in val and "/" not in val:
                sample_params[key] = val
    harvested: dict[str, str] = {}
    if isinstance(data.get("harvested_routes"), dict):
        for k, v in list(data["harvested_routes"].items())[:200]:
            pat = normalize_param_route(str(k or ""))
            val = concrete_route(str(v or ""))
            if pat and ":" in pat and val:
                harvested[pat] = val
    return {
        "v": 1,
        "personas": personas,
        "sample_params": sample_params,
        "harvested_routes": harvested,
    }


def load_capture_config(folder: str, root_path: str = "") -> dict:
    """Read planning/capture-config.json (or .planning/capture-config.json) safely."""
    candidates: list[Path] = []
    if str(folder or "").strip() or str(root_path or "").strip():
        try:
            candidates.append(_capture_config_file(folder, root_path))
        except ValueError:
            pass
    legacy = _legacy_dir(folder)
    if legacy is not None:
        candidates.append(legacy / _CAPTURE_CONFIG_FILE)
    for path in candidates:
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeError):
            continue
        if isinstance(raw, dict):
            return sanitize_capture_config(raw)
    return {"v": 1, "personas": [], "sample_params": {}, "harvested_routes": {}}


def save_capture_config(folder: str, payload: dict, root_path: str = "", *, project_id: int | None = None) -> dict:
    """Persist repo-safe capture config (secrets never written into planning/)."""
    # Store any supplied session cookies/headers outside the repo in ~/.decisions/capture-sessions/.
    if project_id is not None and isinstance(payload, dict):
        for raw in (payload.get("personas") or [])[:12]:
            if not isinstance(raw, dict):
                continue
            slug = re.sub(r"[^a-z0-9]+", "-", str(raw.get("name") or "").lower()).strip("-")
            secret_blob = {
                k: v for k, v in raw.items()
                if str(k).lower() in _SECRET_FIELD_NAMES and v
            }
            if isinstance(raw.get("headers"), dict):
                secret_headers = {
                    hk: hv for hk, hv in raw["headers"].items()
                    if str(hk).lower() in _SECRET_FIELD_NAMES and hv
                }
                if secret_headers:
                    secret_blob["headers"] = secret_headers
            if slug and secret_blob:
                secret_file = Path.home() / ".decisions" / "capture-sessions" / f"project-{int(project_id)}-{slug}.json"
                secret_file.parent.mkdir(parents=True, exist_ok=True)
                secret_file.write_text(json.dumps(secret_blob, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                try:
                    os.chmod(secret_file, 0o600)
                except OSError:
                    pass
    clean = sanitize_capture_config(payload)
    path = _capture_config_file(folder, root_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(clean, indent=2, sort_keys=True) + "\n"
    staged = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".capture-config-", delete=False) as stream:
            staged = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staged, path)
        staged = None
    finally:
        if staged is not None and staged.exists():
            staged.unlink()
    return clean


def workspace_capture_config(workspace_id: int) -> dict:
    workspace, project = _load(workspace_id)
    return load_capture_config(project.folder_location or "", str(workspace.get("root_path") or ""))


def save_workspace_capture_config(workspace_id: int, payload: dict) -> dict:
    workspace, project = _load(workspace_id)
    return save_capture_config(
        project.folder_location or "",
        payload,
        str(workspace.get("root_path") or ""),
        project_id=int(project.id),
    )


def _host(value: str) -> str:
    return (urlparse(value).hostname or "").lower().rstrip(".")


def _clean_url(value, allowed_hosts: set[str] | None = None) -> str:
    raw = str(value or "").strip().rstrip(".,;)")
    if not raw:
        return ""
    if "0.0.0.0" in raw:
        raw = raw.replace("0.0.0.0", "127.0.0.1", 1)
    parsed = urlparse(raw)
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme not in {"http", "https"} or not host:
        return ""
    allowed = _LOCAL_HOSTS | {h.lower().rstrip(".") for h in (allowed_hosts or set()) if h}
    if host not in allowed:
        return ""
    return raw.rstrip("/")


def _kind(command: str) -> str:
    text = str(command or "").lower()
    front = any(token in text for token in _FRONT)
    back = any(token in text for token in _BACK)
    if front and not back:
        return "frontend"
    if back and not front:
        return "backend"
    return ""


def _session_urls(session: dict, allowed_hosts: set[str] | None = None) -> list[str]:
    found = []
    for item in session.get("urls") or []:
        raw = item.get("url") if isinstance(item, dict) else item
        url = _clean_url(raw, allowed_hosts)
        if url and url not in found and _host(url) in _LOCAL_HOSTS:
            found.append(url)
    return found


def _instruction_urls(startup_instructions: str, allowed_hosts: set[str] | None = None) -> list[tuple[str, str]]:
    found = []
    for line in str(startup_instructions or "").splitlines():
        kind = _kind(line)
        for match in _URL.findall(line):
            url = _clean_url(match, allowed_hosts)
            if url and _host(url) in _LOCAL_HOSTS:
                found.append((kind, url))
    return found


def production_url(folder: str, startup_instructions: str = "") -> str:
    """The project's own production origin, or empty.

    Prefers a folder name that is already a hostname (for example
    www.storefront.example.com). Otherwise uses a non-local http(s) URL written in the
    startup instructions. Never invents a host from a generic folder name.
    """
    name = Path(str(folder or "")).name.strip().lower().rstrip(".")
    if name.startswith("www."):
        name = name  # already a host-looking name
    if _HOST.fullmatch(name):
        return f"https://{name}"
    for match in _URL.findall(str(startup_instructions or "")):
        cleaned = str(match).strip().rstrip(".,;)")
        host = _host(cleaned)
        if urlparse(cleaned).scheme in {"http", "https"} and host and host not in _LOCAL_HOSTS and _HOST.fullmatch(host):
            return cleaned.rstrip("/")
    return ""


def describe_targets(running: bool, sessions: list | None, startup_instructions: str = "",
                     production: str = "") -> dict:
    """Frontend and backend addresses from live terminals, then startup instructions.

    Instruction URLs are used only when the terminals are already up. They never
    invent a host the project did not write down. production is the project's
    own production origin and is never used as a local terminal address.
    """
    prod = _clean_url(production, {_host(production)} if production else None)
    if prod and _host(prod) in _LOCAL_HOSTS:
        prod = ""
    if not running:
        return {
            "terminals_up": False, "frontend_url": "", "backend_url": "",
            "production_url": prod, "reason": "" if prod else TERMINALS_DOWN,
        }
    front, back = "", ""
    for session in sessions or []:
        urls = _session_urls(session if isinstance(session, dict) else {})
        if not urls:
            continue
        kind = _kind(str(session.get("command") or ""))
        url = urls[0]
        if kind == "backend" and not back:
            back = url
        elif kind == "frontend" and not front:
            front = url
        elif not kind:
            if not front:
                front = url
            elif not back and url != front:
                back = url
    if not front or not back:
        for kind, url in _instruction_urls(startup_instructions):
            if kind == "backend" and not back:
                back = url
            elif kind == "frontend" and not front:
                front = url
            elif not kind and not front:
                front = url
            elif not kind and not back and url != front:
                back = url
    if not front and not back and not prod:
        return {"terminals_up": True, "frontend_url": "", "backend_url": "",
                "production_url": "", "reason": NO_WEB}
    reason = ""
    if not front and not back and prod:
        reason = ""
    return {"terminals_up": True, "frontend_url": front, "backend_url": back,
            "production_url": prod, "reason": reason}


def capture_plan(
    targets: dict,
    *,
    lane: str,
    route: str,
    saved: bool,
    stale: bool = False,
    force: bool = False,
    sample_params: dict[str, str] | None = None,
    harvested_routes: dict[str, str] | None = None,
) -> dict:
    """Choose read, grab, or skip. Does not launch a browser.

    Prefers a saved image on disk. A hash mismatch (stale=True) does not
    recapture; only force=True (Rescan images) overwrites an existing file.
    Parameterized routes are resolved using harvested concrete links or sample_params.
    """
    if saved and not force:
        return {"action": "read", "url": "", "reason": ""}
    if lane not in {"public", "auth", "app", "frontend", "backend", "workspace", "share", "admin"}:
        return {"action": "skip", "url": "", "reason": "This is not a page capture."}
    path = resolve_concrete_route(route, sample_params=sample_params, harvested_routes=harvested_routes)
    if not path:
        return {"action": "skip", "url": "", "reason": "This route has no concrete page to open."}
    is_backend = lane in {"backend", "admin"}
    base = targets.get("backend_url") if is_backend else targets.get("frontend_url")
    if not base and is_backend:
        base = targets.get("frontend_url")
    # Preserve the literal-route contract. Only substitutions need extra provenance.
    resolution = {"concrete_route": path} if path != route else {}
    if base:
        return {"action": "grab", "url": str(base).rstrip("/") + path, "reason": "", **resolution}
    prod = str(targets.get("production_url") or "").rstrip("/")
    if prod:
        return {"action": "grab", "url": prod + path, "reason": "", **resolution}
    if not targets.get("terminals_up"):
        return {"action": "skip", "url": "", "reason": targets.get("reason") or TERMINALS_DOWN}
    which = "backend" if is_backend else "frontend"
    return {"action": "skip", "url": "", "reason": targets.get("reason") or f"No {which} address is published in the running terminals."}


def _load(workspace_id: int):
    from distr.core.db import get_session
    from distr.core.db.projects import Project
    from distr.core.planning.service import get_workspace

    workspace = get_workspace(int(workspace_id))
    if workspace is None:
        raise LookupError("Plan workspace not found.")
    project_id = workspace.get("project_id")
    if type(project_id) is not int or project_id <= 0:
        raise ValueError("Select a project before using the planning CLI.")
    with get_session() as session:
        project = session.get(Project, project_id)
    if project is None:
        raise LookupError("Project not found.")
    return workspace, project


def _planning_dir(folder: str, root_path: str = "") -> Path:
    if str(root_path or "").strip():
        planning = Path(root_path).expanduser().resolve()
        root = Path(folder).expanduser().resolve() if str(folder or "").strip() else planning.parent
        if folder and (planning.parent != root and planning not in (root / ".planning", root / "planning")):
            # Allow workspace.root_path when it is folder/.planning (or a plain folder/planning).
            if planning.parent != root:
                raise ValueError("Invalid project folder.")
        return planning
    root = Path(folder).expanduser().resolve()
    planning = (root / ".planning").resolve()
    if planning.parent != root:
        raise ValueError("Invalid project folder.")
    return planning


def _legacy_dir(folder: str) -> Path | None:
    """The plain planning/ folder of a project that was not migrated to .planning/ (read only)."""
    if not str(folder or "").strip():
        return None
    root = Path(folder).expanduser().resolve()
    legacy = (root / "planning").resolve()
    if legacy.parent != root:
        return None
    return legacy


def _find_saved(folder: str, screen_id: str, root_path: str = "") -> Path | None:
    if not _SCREEN.fullmatch(str(screen_id or "")):
        return None
    dirs = []
    if str(folder or "").strip() or str(root_path or "").strip():
        dirs.append(_planning_dir(folder, root_path))
    legacy = _legacy_dir(folder)
    if legacy is not None:
        dirs.append(legacy)
    for directory in dirs:
        if not directory.is_dir():
            continue
        for ext in _IMAGE:
            path = directory / f"{screen_id}{ext}"
            if path.is_file():
                return path
    return None


def _meta_path(image: Path) -> Path:
    return image.with_suffix(".json")


def _read_meta(image: Path) -> dict:
    path = _meta_path(image)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_meta(image: Path, payload: dict) -> None:
    path = _meta_path(image)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _saved_names(folder: str, root_path: str = "") -> list[str]:
    names: list[str] = []
    seen: set[str] = set()
    dirs = []
    if str(folder or "").strip() or str(root_path or "").strip():
        dirs.append(_planning_dir(folder, root_path))
    legacy = _legacy_dir(folder)
    if legacy is not None:
        dirs.append(legacy)
    for directory in dirs:
        if not directory.is_dir():
            continue
        for path in sorted(directory.iterdir()):
            if path.is_file() and path.suffix.lower() in _IMAGE and path.stem not in seen:
                seen.add(path.stem)
                names.append(path.name)
    return names


_AUTH_SCREEN_WORDS = (
    "login", "log-in", "signin", "sign-in", "register", "signup", "sign-up",
    "password", "activate", "activation", "reset", "oauth", "sso", "auth",
)
_LOGIN_PATH_RE = re.compile(r"(^|/)(login|log-in|signin|sign-in|accounts/login|admin/login)(/|$)", re.I)


def _is_auth_screen_or_route(screen_id: str, route: str) -> bool:
    sid = str(screen_id or "").strip().lower()
    rt = str(route or "").strip().lower()
    return any(w in sid for w in _AUTH_SCREEN_WORDS) or any(w in rt for w in _AUTH_SCREEN_WORDS)


def _control_button_texts(meta: dict) -> set[str]:
    controls = meta.get("controls") if isinstance(meta, dict) else None
    if not isinstance(controls, dict):
        return set()
    buttons = controls.get("buttons")
    if not isinstance(buttons, list):
        return set()
    return {
        str(btn.get("text") or "").strip().lower()
        for btn in buttons
        if isinstance(btn, dict) and str(btn.get("text") or "").strip()
    }


def evaluate_shot_identity(screen_id: str, meta: dict | None) -> dict:
    """Verify whether a saved capture actually represents the requested page, role, and destination.

    A guest redirect to a customer or admin login form must never masquerade as a signed-in preview.
    """
    data = meta if isinstance(meta, dict) else {}
    url = str(data.get("url") or "").strip()
    requested_route = (urlparse(url).path or "/").rstrip("/") or "/" if url else ""
    health = data.get("health") if isinstance(data.get("health"), dict) else {}
    final_url = str(health.get("concrete_url") or data.get("final_url") or url).strip()
    final_route = (urlparse(final_url).path or "/").rstrip("/") or "/" if final_url else ""
    status_code = health.get("status_code")
    try:
        status_int = int(status_code) if status_code is not None else None
    except (TypeError, ValueError):
        status_int = None

    is_auth_target = _is_auth_screen_or_route(screen_id, requested_route)
    btn_texts = _control_button_texts(data)
    quarantine_reason = ""

    if health.get("redirected_to_login") is True:
        quarantine_reason = "redirected_to_login"
    elif status_int is not None and status_int >= 400:
        quarantine_reason = f"http_{status_int}"
    elif final_route and not is_auth_target and _LOGIN_PATH_RE.search(final_route):
        quarantine_reason = "redirected_to_login"
    elif not is_auth_target:
        # Legacy captures (before health metadata) can still hold a customer or Django-admin login form.
        if "login" in btn_texts and "toggle password visibility" in btn_texts:
            quarantine_reason = "guest_login_redirect"
        elif "log in arrow_forward" in btn_texts or ("log in" in btn_texts and str(screen_id or "").lower().startswith("admin-")):
            quarantine_reason = "admin_login_redirect"

    host = _host(final_url or url)
    source = str(data.get("source") or health.get("source") or ("local" if host in _LOCAL_HOSTS else ("live" if host else "unknown")))
    role = str(data.get("role") or health.get("role") or ("guest" if quarantine_reason in {"redirected_to_login", "guest_login_redirect", "admin_login_redirect"} else "unknown"))
    state = str(data.get("state") or health.get("state") or "default")
    viewport = data.get("viewport") or health.get("viewport") or dict(_SHOT_VIEWPORT)
    revision = str(data.get("wire_hash") or "")

    return {
        "valid": not bool(quarantine_reason),
        "quarantined": bool(quarantine_reason),
        "quarantine_reason": quarantine_reason,
        "requested_route": requested_route,
        "final_url": final_url,
        "role": role,
        "state": state,
        "viewport": viewport,
        "source": source,
        "revision": revision,
    }


def invalidate_quarantined_thumbnails(folder: str, root_path: str = "") -> dict:
    """Remove derived Pencil thumbnail caches for captures that fail identity validation.

    Manual .pen scene files and wire documents are never modified or deleted.
    """
    dirs = []
    if str(folder or "").strip() or str(root_path or "").strip():
        try:
            dirs.append(_planning_dir(folder, root_path))
        except ValueError:
            pass
    legacy = _legacy_dir(folder)
    if legacy is not None:
        dirs.append(legacy)
    quarantined: dict[str, str] = {}
    removed_files = 0
    for directory in dirs:
        if not directory.is_dir():
            continue
        for path in sorted(directory.iterdir()):
            if not path.is_file() or path.suffix.lower() not in _IMAGE:
                continue
            sid = path.stem
            if not _SCREEN.fullmatch(sid) or sid in quarantined:
                continue
            if _pencil_scene_path(folder, root_path, sid) is not None:
                continue
            meta = _read_meta(path)
            ident = evaluate_shot_identity(sid, meta)
            if not ident["quarantined"]:
                continue
            quarantined[sid] = ident["quarantine_reason"]
            for derived in (
                directory / f"{sid}.pencil-thumb.svg",
                directory / f"{sid}.pencil-thumb.json",
            ):
                if derived.is_file():
                    derived.unlink(missing_ok=True)
                    removed_files += 1
    return {"quarantined": quarantined, "removed_files": removed_files}


def _shot_records(folder: str, root_path: str = "", hashes: dict[str, str] | None = None) -> dict[str, dict]:
    records = {}
    hashes = hashes or {}
    dirs = []
    if str(folder or "").strip() or str(root_path or "").strip():
        dirs.append(_planning_dir(folder, root_path))
    legacy = _legacy_dir(folder)
    if legacy is not None:
        dirs.append(legacy)
    for directory in dirs:
        if not directory.is_dir():
            continue
        for path in sorted(directory.iterdir()):
            if not path.is_file() or path.suffix.lower() not in _IMAGE or path.stem in records:
                continue
            if not _SCREEN.fullmatch(path.stem):
                continue
            meta = _read_meta(path)
            captured = str(meta.get("captured_at") or "")
            wire_hash = str(meta.get("wire_hash") or "")
            expected = hashes.get(path.stem)
            identity = evaluate_shot_identity(path.stem, meta)
            current = (
                bool(captured)
                and identity["valid"]
                and (not expected or not wire_hash or wire_hash == expected)
            )
            url = str(meta.get("url") or "")
            route = urlparse(url).path or ""
            health = dict(meta.get("health")) if isinstance(meta.get("health"), dict) else {}
            if identity["quarantine_reason"] in {"redirected_to_login", "guest_login_redirect", "admin_login_redirect"}:
                health["redirected_to_login"] = True
            records[path.stem] = {
                "captured_at": captured, "current": current, "name": path.name,
                "url": url, "route": route,
                "concrete_url": str(health.get("concrete_url") or url),
                "health": health,
                "identity": identity,
                "quarantined": identity["quarantined"],
                "quarantine_reason": identity["quarantine_reason"],
            }
    return records


def _image_url(workspace_id: int, screen_id: str) -> str:
    return f"/api/workflows/studio/plan-workspaces/{int(workspace_id)}/interface-shots/{screen_id}"


def _wire_hashes(workspace: dict) -> dict[str, str]:
    from distr.core.planning.interface_rebuild import screen_hashes

    item = next((row for row in workspace.get("items") or []
                 if row.get("item_type") == "flows" and row.get("content_format") == "wire"), None)
    if not item:
        return {}
    return screen_hashes(item.get("content") or "")


def _targets_for(project) -> dict:
    from distr.core.project_startup_terminals import project_startup_terminals_running
    from distr.core.terminal import get_startup_sessions_for_project

    project_id = int(project.id)
    try:
        running = bool(project_startup_terminals_running(project_id))
        sessions = get_startup_sessions_for_project(project_id, purpose="startup") if running else []
    except Exception:
        logger.exception("Interface shot status failed")
        running, sessions = False, []
    prod = production_url(project.folder_location or "", project.startup_instructions or "")
    targets = describe_targets(running, sessions, project.startup_instructions or "", production=prod)
    if not running and _is_self_project(project.folder_location or ""):
        targets.update({"terminals_up": True, "frontend_url": _SELF_APP_URL,
                        "backend_url": _SELF_APP_URL, "reason": ""})
    if not running and not targets["production_url"] and not targets["reason"] and not targets.get("frontend_url"):
        targets["reason"] = TERMINALS_DOWN
    return targets


def _is_self_project(folder: str) -> bool:
    try:
        return bool(str(folder or "").strip()) and Path(folder).expanduser().resolve() == _SELF_ROOT
    except OSError:
        return False


def _attempt_key(workspace_id: int, screen_id: str) -> str:
    return f"{int(workspace_id)}:{screen_id}"


def _read_attempts() -> dict:
    try:
        data = json.loads(_ATTEMPT_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _recent_attempt(workspace_id: int, screen_id: str) -> dict | None:
    row = _read_attempts().get(_attempt_key(workspace_id, screen_id))
    if not isinstance(row, dict):
        return None
    try:
        at = float(row.get("at") or 0)
    except (TypeError, ValueError):
        return None
    return row if time.time() - at < _RETRY_SECONDS else None


def _record_attempt(workspace_id: int, screen_id: str, reason: str | None) -> None:
    """Remember a failed capture, or forget it after a success. Best effort."""
    try:
        attempts = _read_attempts()
        key = _attempt_key(workspace_id, screen_id)
        if reason is None:
            if key not in attempts:
                return
            attempts.pop(key, None)
        else:
            attempts[key] = {"at": time.time(), "reason": reason}
        _ATTEMPT_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _ATTEMPT_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(attempts, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, _ATTEMPT_FILE)
    except OSError:
        logger.debug("Interface shot attempt log not written", exc_info=True)


def interface_shot_status(workspace_id: int) -> dict:
    """Whether page images can be fetched, plus filenames already in planning/."""
    workspace, project = _load(workspace_id)
    targets = _targets_for(project)
    root_path = str(workspace.get("root_path") or "")
    hashes = _wire_hashes(workspace)
    shots = _shot_records(project.folder_location or "", root_path, hashes)
    for name, row in shots.items():
        row["image"] = _image_url(int(workspace_id), name)
        row["thumb"] = row["image"] + "?thumb=1"
        if has_before_shot(project.folder_location or "", name, root_path):
            row["before_available"] = True
            row["before_url"] = row["image"] + "/before"
        saved_path = _find_saved(project.folder_location or "", name, root_path)
        if saved_path is not None and isinstance(_read_meta(saved_path).get("layouts"), dict) and _read_meta(saved_path).get("layouts"):
            row["stencil"] = row["image"] + "?stencil=1"
    thumbnails = interface_thumbnails(int(workspace_id), project.folder_location or "", root_path)
    return {
        **targets,
        "saved": _saved_names(project.folder_location or "", root_path),
        "shots": shots,
        "pencil_thumbnails": thumbnails,
        "interface_thumbnails": thumbnails,
    }


def _thumbnail_for(path: Path) -> Path:
    """A small JPEG beside the original capture, rebuilt when the capture is newer."""
    thumb = path.with_name(f"{path.stem}.thumb.jpg")
    try:
        if thumb.is_file() and thumb.stat().st_mtime >= path.stat().st_mtime and thumb.stat().st_size > 0:
            return thumb
    except OSError:
        pass
    from PIL import Image
    with Image.open(path) as image:
        rgb = image.convert("RGB")
        rgb.thumbnail((480, 300), Image.Resampling.LANCZOS)
        tmp = thumb.with_suffix(".tmp.jpg")
        rgb.save(tmp, "JPEG", quality=72, optimize=True)
        tmp.replace(thumb)
    return thumb


_DIR_CACHE: dict[int, tuple[str, str, float]] = {}
_DIR_CACHE_TTL = 120.0
_dir_lock = threading.Lock()


def _workspace_dirs(workspace_id: int) -> tuple[str, str]:
    """Project folder + planning dir, without loading the full workspace (thumbs must stay cheap)."""
    wid = int(workspace_id)
    now = time.time()
    with _dir_lock:
        hit = _DIR_CACHE.get(wid)
        if hit and now - hit[2] < _DIR_CACHE_TTL:
            return hit[0], hit[1]
    from distr.core.db import get_session
    from distr.core.db.projects import Project
    from distr.core.db.workflow import PlanWorkspace

    with get_session() as session:
        row = session.get(PlanWorkspace, wid)
        if row is None:
            raise LookupError("Plan workspace not found.")
        folder = ""
        if row.project_id:
            project = session.get(Project, int(row.project_id))
            folder = str(project.folder_location or "") if project is not None else ""
        root = str(row.root_path or "")
    with _dir_lock:
        _DIR_CACHE[wid] = (folder, root, now)
    return folder, root


def _render_stencil_svg(lines: list[str]) -> str:
    """Render a crisp 240x148 miniature wireframe SVG from probed layout-v2 DSL lines."""
    W, H = 240, 148
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}">',
        f'<rect width="{W}" height="{H}" fill="#f8fafc"/>',
    ]
    has_header = any(re.match(r'^\s*(header|nav)\b', l) for l in lines)
    has_footer = any(re.match(r'^\s*footer\b', l) for l in lines)
    has_sidebar = any(re.match(r'^\s*sidebar\b', l) for l in lines)
    grid_match = next((re.search(r'\bcolumns=(\d+)', l) for l in lines if re.match(r'^\s*grid\b', l) and 'columns=' in l), None)
    grid_cols = max(2, min(4, int(grid_match.group(1)))) if grid_match else 0
    inputs = sum(1 for l in lines if re.match(r'^\s*(input|textarea|select)\b', l))
    buttons = sum(1 for l in lines if re.match(r'^\s*button\b', l))
    images = sum(1 for l in lines if re.match(r'^\s*image\b', l))
    headings = [m.group(1)[:24] for l in lines for m in [re.match(r'^\s*heading\s+"([^"]+)"', l)] if m]

    y = 6
    if has_header:
        parts.append(f'<rect x="6" y="{y}" width="{W - 12}" height="14" rx="3" fill="#475569"/>')
        parts.append(f'<rect x="12" y="{y + 4}" width="26" height="6" rx="1.5" fill="#e2e8f0"/>')
        for i in range(3):
            parts.append(f'<rect x="{W - 22 - i * 18}" y="{y + 5}" width="13" height="4" rx="1" fill="#cbd5e1"/>')
        y += 19

    footer_h = 12 if has_footer else 0
    body_h = max(36, H - y - footer_h - 6)
    main_x = 6
    main_w = W - 12
    if has_sidebar:
        sb_w = 46
        parts.append(f'<rect x="6" y="{y}" width="{sb_w}" height="{body_h}" rx="3" fill="#ffffff" stroke="#e2e8f0"/>')
        for i in range(min(6, max(3, body_h // 14))):
            parts.append(f'<rect x="11" y="{y + 6 + i * 11}" width="{sb_w - 12}" height="5" rx="1.5" fill="#cbd5e1"/>')
        main_x = 6 + sb_w + 6
        main_w = W - main_x - 6

    if grid_cols >= 2:
        # Category / product grid layout
        parts.append(f'<rect x="{main_x}" y="{y}" width="{main_w}" height="9" rx="2" fill="#94a3b8"/>')
        gy = y + 13
        gap = 5
        cw = (main_w - gap * (grid_cols - 1)) / grid_cols
        rows_n = 2 if body_h > 64 else 1
        ch = min(40, (body_h - 15 - gap * (rows_n - 1)) / rows_n)
        for r in range(rows_n):
            for c in range(grid_cols):
                cx = main_x + c * (cw + gap)
                cy = gy + r * (ch + gap)
                parts.append(f'<rect x="{cx:.1f}" y="{cy:.1f}" width="{cw:.1f}" height="{ch:.1f}" rx="3" fill="#e2e8f0" stroke="#cbd5e1"/>')
                parts.append(f'<rect x="{cx + 3:.1f}" y="{cy + ch - 8:.1f}" width="{max(8, cw - 6):.1f}" height="5" rx="1" fill="#94a3b8"/>')
    elif inputs >= 1:
        # Centered form / auth card layout
        fw = min(main_w - 16, 128)
        fx = main_x + (main_w - fw) / 2
        fh = min(body_h, 96)
        fy = y + max(0, (body_h - fh) / 2)
        parts.append(f'<rect x="{fx:.1f}" y="{fy:.1f}" width="{fw:.1f}" height="{fh:.1f}" rx="5" fill="#ffffff" stroke="#cbd5e1"/>')
        parts.append(f'<rect x="{fx + 24:.1f}" y="{fy + 9:.1f}" width="{fw - 48:.1f}" height="7" rx="2" fill="#334155"/>')
        n_in = min(3, max(1, inputs))
        for i in range(n_in):
            iy = fy + 22 + i * 16
            if iy + 11 < fy + fh - 18:
                parts.append(f'<rect x="{fx + 12:.1f}" y="{iy:.1f}" width="{fw - 24:.1f}" height="11" rx="2" fill="#f8fafc" stroke="#cbd5e1"/>')
        parts.append(f'<rect x="{fx + 12:.1f}" y="{fy + fh - 18:.1f}" width="{fw - 24:.1f}" height="11" rx="3" fill="#2563eb"/>')
    else:
        # Editorial / content sections
        parts.append(f'<rect x="{main_x}" y="{y}" width="{min(main_w, 120)}" height="8" rx="2" fill="#334155"/>')
        cy = y + 13
        if images >= 1:
            parts.append(f'<rect x="{main_x}" y="{cy}" width="{main_w}" height="34" rx="4" fill="#e2e8f0" stroke="#cbd5e1"/>')
            cy += 40
        for i in range(3):
            if cy + 6 < y + body_h:
                w_bar = main_w if i < 2 else main_w * 0.65
                parts.append(f'<rect x="{main_x}" y="{cy}" width="{w_bar:.1f}" height="5" rx="1.5" fill="#cbd5e1"/>')
                cy += 9
        if buttons >= 1 and cy + 12 <= y + body_h:
            parts.append(f'<rect x="{main_x}" y="{cy + 2}" width="48" height="11" rx="3" fill="#2563eb"/>')

    if has_footer:
        parts.append(f'<rect x="6" y="{H - footer_h - 4}" width="{W - 12}" height="{footer_h}" rx="2" fill="#cbd5e1"/>')

    parts.append('</svg>')
    return "".join(parts)


def _stencil_svg_for(path: Path) -> Path | None:
    meta = _read_meta(path)
    layouts = meta.get("layouts") if isinstance(meta.get("layouts"), dict) else {}
    if not layouts:
        return None
    svg_path = path.with_name(f"{path.stem}.stencil.svg")
    meta_file = _meta_path(path)
    try:
        src_mtime = meta_file.stat().st_mtime if meta_file.is_file() else path.stat().st_mtime
        if svg_path.is_file() and svg_path.stat().st_mtime >= src_mtime and svg_path.stat().st_size > 0:
            return svg_path
    except OSError:
        pass
    from distr.core.planning.layout_probe import sanitize_lines
    lines: list[str] = []
    for tier in sorted(layouts.keys(), key=lambda k: int(k) if str(k).isdigit() else 0, reverse=True):
        cleaned = sanitize_lines(layouts.get(tier))
        if cleaned:
            lines = cleaned
            break
    if not lines:
        return None
    svg = _render_stencil_svg(lines)
    tmp = svg_path.with_suffix(".tmp.svg")
    tmp.write_text(svg, encoding="utf-8")
    tmp.replace(svg_path)
    return svg_path


_PENCIL_THUMB_VERSION = "pencil-outline-thumb-v1"


def _stencil_lines_for_meta(meta: dict) -> list[str]:
    layouts = meta.get("layouts") if isinstance(meta.get("layouts"), dict) else {}
    if not layouts:
        return []
    from distr.core.planning.layout_probe import sanitize_lines

    for tier in sorted(layouts.keys(), key=lambda k: int(k) if str(k).isdigit() else 0, reverse=True):
        cleaned = sanitize_lines(layouts.get(tier))
        if cleaned:
            return cleaned
    return []


def _layout_from_stencil_lines(lines: list[str]) -> dict:
    """Turn saved layout-v2 stencil lines into the geometry compile_outline expects."""
    first = lines[0] if lines else ""
    vw = int(re.search(r"\bvw=(\d+)", first).group(1)) if re.search(r"\bvw=(\d+)", first) else 1440
    ph = int(re.search(r"\bph=(\d+)", first).group(1)) if re.search(r"\bph=(\d+)", first) else 900
    vw = max(240, min(vw, 4096))
    ph = max(240, min(ph, 8192))
    records = []
    stack = [{"key": 0, "x": 0, "y": 0, "width": vw, "height": ph, "cursor": 0}]

    def attr(line, name):
        match = re.search(rf"\b{name}=([^\s]+)", line)
        if not match:
            return ""
        value = match.group(1)
        return value[1:-1] if len(value) >= 2 and value[0] == value[-1] == '"' else value

    heights = {"header": 56, "nav": 32, "footer": 40, "sidebar": 320, "main": 420, "section": 120,
               "card": 120, "grid": 220, "row": 80, "form": 180, "input": 36, "button": 36,
               "image": 120, "heading": 28, "text": 16, "link": 16, "table": 140}
    dark = {"header": [71, 85, 105, 1]}
    light = {"footer": [226, 232, 240, 1], "sidebar": [226, 232, 240, 1], "card": [241, 245, 249, 1],
             "section": [248, 250, 252, 1], "grid": [241, 245, 249, 1], "input": [255, 255, 255, 1],
             "button": [37, 99, 235, 1], "image": [214, 223, 233, 1]}
    for idx, raw in enumerate(lines[1:], start=1):
        if not raw.strip():
            continue
        depth = max(0, (len(raw) - len(raw.lstrip(" "))) // 2)
        depth = min(depth, len(stack) - 1)
        parent = stack[depth]
        text = raw.strip()
        tag = (text.split(None, 1)[0] or "section").lower()
        if not re.fullmatch(r"[a-z][a-z0-9-]*", tag):
            tag = "section"
        label = ""
        quoted = re.search(r'"([^"]{1,120})"', text)
        if quoted:
            label = quoted.group(1)
        gap = int(attr(text, "gap") or 8) if str(attr(text, "gap") or "8").isdigit() else 8
        gap = max(0, min(gap, 48))
        width = attr(text, "w")
        height = attr(text, "h")
        try:
            w = int(float(width.rstrip("px"))) if width else 0
        except ValueError:
            w = 0
        try:
            h = int(float(height.rstrip("px"))) if height else 0
        except ValueError:
            h = 0
        if w <= 0:
            w = max(120, parent["width"] - 32) if tag not in {"button", "input", "sidebar"} else (180 if tag == "button" else (220 if tag == "input" else 220))
        if h <= 0:
            h = heights.get(tag, 72)
        w = min(w, max(80, parent["width"] - 8))
        h = max(8, min(h, max(40, parent["height"] - 4)))
        x = parent["x"] + (12 if depth > 0 else 8)
        y = parent["y"] + parent["cursor"]
        if y + h > parent["y"] + parent["height"]:
            y = parent["y"] + max(0, parent["height"] - h)
        rec = {"k": idx, "p": parent["key"], "t": tag, "r": [x, y, w, h]}
        if tag in dark:
            rec["bg"] = dark[tag]
        elif tag in light:
            rec["bg"] = light[tag]
        if tag in {"card", "section", "grid", "input", "button", "image", "table"}:
            rec["bd"] = True
            rec["rad"] = 4
        if label and tag in {"text", "heading", "link", "button", "input", "select", "textarea", "card", "section"}:
            rec["lines"] = [[x + 6, y + max(2, (h - 14) / 2), max(4, w - 12), min(max(8, h - 4), 16), label]]
        records.append(rec)
        parent["cursor"] += h + gap
        child = {"key": idx, "x": x, "y": y, "width": w, "height": h, "cursor": 0}
        stack = stack[:depth + 1] + [child]
    return {"vw": vw, "ph": ph, "records": records}


def _pencil_scene_path(folder: str, root_path: str, screen_id: str) -> Path | None:
    dirs = []
    if str(folder or "").strip() or str(root_path or "").strip():
        try:
            dirs.append(_planning_dir(folder, root_path))
        except ValueError:
            pass
    legacy = _legacy_dir(folder)
    if legacy is not None:
        dirs.append(legacy)
    for directory in dirs:
        path = directory / "scenes" / f"{screen_id}.pen"
        if path.is_file():
            return path
    return None


def _pencil_thumb_meta_path(folder: str, root_path: str, screen_id: str) -> tuple[Path, Path]:
    planning = _planning_dir(folder, root_path)
    return planning / f"{screen_id}.pencil-thumb.svg", planning / f"{screen_id}.pencil-thumb.json"


def _render_pencil_outline(folder: str, root_path: str, screen_id: str) -> tuple[str, str] | None:
    from distr.core.planning.open_pencil_sync import compile_outline, outline_svg, pen_scene_outline_svg

    scene_path = _pencil_scene_path(folder, root_path, screen_id)
    if scene_path is not None:
        try:
            raw = scene_path.read_bytes()
            scene = json.loads(raw.decode("utf-8"))
            svg = pen_scene_outline_svg(scene)
            stat = scene_path.stat()
            key = hashlib.sha256(
                _PENCIL_THUMB_VERSION.encode() + b"\n" + raw + str(stat.st_mtime_ns).encode()
            ).hexdigest()[:24]
            return svg, key
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            pass
    saved = _find_saved(folder, screen_id, root_path)
    meta = _read_meta(saved) if saved is not None else {}
    if not meta:
        planning = _planning_dir(folder, root_path)
        meta_file = planning / f"{screen_id}.json"
        if meta_file.is_file():
            try:
                data = json.loads(meta_file.read_text(encoding="utf-8"))
                meta = data if isinstance(data, dict) else {}
            except (OSError, json.JSONDecodeError, UnicodeError):
                meta = {}
    if meta and evaluate_shot_identity(screen_id, meta)["quarantined"]:
        return None
    lines = _stencil_lines_for_meta(meta)
    if not lines:
        return None
    try:
        layout = _layout_from_stencil_lines(lines)
        if not layout["records"]:
            return None
        doc, _anchors, _unsupported = compile_outline(layout, screen_id)
        svg = outline_svg(doc, layout["ph"])
    except (ValueError, KeyError, TypeError, ZeroDivisionError):
        return None
    stamp = str(meta.get("captured_at") or "")
    mtime = saved.stat().st_mtime_ns if saved is not None else 0
    key = hashlib.sha256(
        (_PENCIL_THUMB_VERSION + "\n" + stamp + "\n" + str(mtime) + "\n" + "\n".join(lines)).encode()
    ).hexdigest()[:24]
    return svg, key


def _pencil_thumb_file(folder: str, root_path: str, screen_id: str) -> tuple[Path, str] | None:
    rendered = _render_pencil_outline(folder, root_path, screen_id)
    if rendered is None:
        return None
    svg, key = rendered
    svg_path, meta_path = _pencil_thumb_meta_path(folder, root_path, screen_id)
    try:
        if svg_path.is_file() and svg_path.stat().st_size > 0 and meta_path.is_file():
            cached = json.loads(meta_path.read_text(encoding="utf-8"))
            if isinstance(cached, dict) and cached.get("key") == key:
                return svg_path, key
    except (OSError, json.JSONDecodeError, UnicodeError):
        pass
    svg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = svg_path.with_suffix(".tmp.svg")
    tmp.write_text(svg, encoding="utf-8")
    os.replace(tmp, svg_path)
    tmp_meta = meta_path.with_suffix(".tmp.json")
    tmp_meta.write_text(json.dumps({"key": key, "renderer": _PENCIL_THUMB_VERSION}, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp_meta, meta_path)
    return svg_path, key


def pencil_thumbnail_file(workspace_id: int, screen_id: str) -> tuple[Path, str]:
    """Revision-cached Pencil outline SVG for one saved page. Never falls back to a live capture."""
    if not _SCREEN.fullmatch(str(screen_id or "")):
        raise ValueError("Invalid page id.")
    folder, root_path = _workspace_dirs(workspace_id)
    found = _pencil_thumb_file(folder, root_path, screen_id)
    if found is None:
        raise LookupError("No Pencil thumbnail for that page.")
    return found[0], "image/svg+xml"


def _pencil_thumb_url(workspace_id: int, screen_id: str) -> str:
    return f"/api/workflows/studio/plan-workspaces/{int(workspace_id)}/pencil-thumb/{screen_id}"


def interface_thumbnails(workspace_id: int, folder: str, root_path: str = "") -> dict[str, dict]:
    """Per-page Pencil outline thumbnail records, separate from real browser shots."""
    names: list[str] = []
    seen: set[str] = set()
    try:
        for name in _saved_names(folder, root_path):
            stem = Path(name).stem
            if _SCREEN.fullmatch(stem) and stem not in seen:
                seen.add(stem)
                names.append(stem)
    except (OSError, ValueError):
        pass
    dirs = []
    if str(folder or "").strip() or str(root_path or "").strip():
        try:
            dirs.append(_planning_dir(folder, root_path))
        except ValueError:
            pass
    legacy = _legacy_dir(folder)
    if legacy is not None:
        dirs.append(legacy)
    for directory in dirs:
        scenes = directory / "scenes"
        if not scenes.is_dir():
            continue
        for path in sorted(scenes.glob("*.pen")):
            stem = path.stem
            if _SCREEN.fullmatch(stem) and stem not in seen:
                seen.add(stem)
                names.append(stem)
    result: dict[str, dict] = {}
    for name in names[:200]:
        scene_path = _pencil_scene_path(folder, root_path, name)
        has_scene = scene_path is not None
        if not has_scene:
            saved = _find_saved(folder, name, root_path)
            meta = _read_meta(saved) if saved is not None else {}
            ident = evaluate_shot_identity(name, meta) if meta else None
            if ident and ident["quarantined"]:
                result[name] = {
                    "src": "",
                    "status": "quarantined",
                    "key": "",
                    "source": "capture",
                    "quarantine_reason": ident["quarantine_reason"],
                    "identity": ident,
                }
                continue
        found = None
        try:
            found = _pencil_thumb_file(folder, root_path, name)
        except (OSError, ValueError):
            found = None
        if found is None:
            result[name] = {"src": "", "status": "missing", "key": ""}
        else:
            key = found[1]
            entry = {
                "src": f"{_pencil_thumb_url(workspace_id, name)}?v={key}",
                "status": "ready",
                "key": key,
                "source": "scene" if has_scene else "capture",
            }
            if has_scene and scene_path is not None:
                try:
                    from distr.core.planning.open_pencil_sync import scene_revision_envelope
                    scene_obj = json.loads(scene_path.read_text(encoding="utf-8"))
                    env = scene_revision_envelope(scene_obj, screen_id=name, scene_path=scene_path.name)
                    if scene_obj.get("document", {}).get("renderer") == "measured-v1":
                        entry["renderer"] = "measured-v1"
                        if scene_obj["document"].get("comparison") == "local-v1":
                            entry["comparison"] = "local-v1"
                    entry["revision"] = env["revision"]
                    entry["digest"] = env["digest"]
                except (OSError, ValueError, TypeError, json.JSONDecodeError):
                    pass
            result[name] = entry
    return result


def interface_shot_file(workspace_id: int, screen_id: str, *, thumb: bool = False, phone: bool = False, stencil: bool = False) -> tuple[Path, str]:
    """One image already saved for this screen id. No directory walk past planning/."""
    if not _SCREEN.fullmatch(str(screen_id or "")):
        raise ValueError("Invalid page id.")
    folder, root_path = _workspace_dirs(workspace_id)
    path = _find_saved(folder, screen_id, root_path)
    if path is None:
        raise LookupError("No screenshot for that page.")
    if stencil:
        svg_path = _stencil_svg_for(path)
        if svg_path is not None:
            return svg_path, "image/svg+xml"
        raise LookupError("No stencil thumbnail for that page.")
    if phone:
        phone_path = path.with_name(f"{path.stem}.phone.png")
        if phone_path.is_file():
            return phone_path, "image/png"
        raise LookupError("No phone screenshot for that page.")
    if thumb:
        return _thumbnail_for(path), "image/jpeg"
    return path, _IMAGE[path.suffix.lower()]


def _before_shot_path(folder: str, screen_id: str, root_path: str = "", *, phone: bool = False) -> Path:
    sid = str(screen_id or "").strip()
    if not _SCREEN.fullmatch(sid):
        raise ValueError("Invalid page id.")
    name = f"{sid}.phone.before.png" if phone else f"{sid}.before.png"
    return _planning_dir(folder, root_path) / name


def _find_before_shot(folder: str, screen_id: str, root_path: str = "", *, phone: bool = False) -> Path | None:
    sid = str(screen_id or "").strip()
    if not _SCREEN.fullmatch(sid):
        return None
    name = f"{sid}.phone.before.png" if phone else f"{sid}.before.png"
    dirs = []
    if str(folder or "").strip() or str(root_path or "").strip():
        try:
            dirs.append(_planning_dir(folder, root_path))
        except ValueError:
            pass
    legacy = _legacy_dir(folder)
    if legacy is not None:
        dirs.append(legacy)
    for directory in dirs:
        candidate = directory / name
        if candidate.is_file():
            return candidate
    return None


def has_before_shot(folder: str, screen_id: str, root_path: str = "", *, phone: bool = False) -> bool:
    """Return True if an archived before screenshot exists for screen_id."""
    return _find_before_shot(folder, screen_id, root_path, phone=phone) is not None


def _atomic_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    staged = None
    try:
        with tempfile.NamedTemporaryFile(dir=dst.parent, prefix=".before-", suffix=dst.suffix, delete=False) as tmp:
            staged = Path(tmp.name)
        shutil.copy2(src, staged)
        os.replace(staged, dst)
        staged = None
    finally:
        if staged is not None and staged.exists():
            staged.unlink(missing_ok=True)


def archive_before_shot(folder: str, screen_id: str, root_path: str = "") -> bool:
    """Archive the current desktop (and phone, if present) shot as .before.png before recapture."""
    sid = str(screen_id or "").strip()
    if not _SCREEN.fullmatch(sid):
        raise ValueError("Invalid page id.")
    current = _find_saved(folder, sid, root_path)
    if current is None or not current.is_file():
        return False
    desktop_before = _before_shot_path(folder, sid, root_path, phone=False)
    _atomic_copy(current, desktop_before)
    phone_current = current.with_name(f"{current.stem}.phone.png")
    if phone_current.is_file():
        phone_before = _before_shot_path(folder, sid, root_path, phone=True)
        _atomic_copy(phone_current, phone_before)
    return True


def interface_shot_before_file(workspace_id: int, screen_id: str, *, phone: bool = False) -> tuple[Path, str]:
    """Serve the archived .before.png (or .phone.before.png) for one screen."""
    sid = str(screen_id or "").strip()
    if not _SCREEN.fullmatch(sid):
        raise ValueError("Invalid page id.")
    folder, root_path = _workspace_dirs(workspace_id)
    path = _find_before_shot(folder, sid, root_path, phone=phone)
    if path is None:
        raise LookupError("No before screenshot for that page.")
    return path, "image/png"


def clear_before_shot(workspace_id: int, screen_id: str) -> dict:
    """Remove archived desktop and phone before snapshots when the user clicks Keep."""
    sid = str(screen_id or "").strip()
    if not _SCREEN.fullmatch(sid):
        raise ValueError("Invalid page id.")
    folder, root_path = _workspace_dirs(workspace_id)
    removed = False
    for phone in (False, True):
        path = _find_before_shot(folder, sid, root_path, phone=phone)
        if path is not None and path.is_file():
            path.unlink(missing_ok=True)
            removed = True
    return {"screen_id": sid, "cleared": removed, "before_available": False}


def diff_recapture_interface_shot(workspace_id: int, *, screen_id: str, route: str = "", lane: str = "") -> dict:
    """Archive existing shot as .before.png, recapture, and return before/after diff metadata."""
    sid = str(screen_id or "").strip()
    if not _SCREEN.fullmatch(sid):
        raise ValueError("Invalid page id.")
    workspace, project = _load(workspace_id)
    folder = project.folder_location or ""
    root_path = str(workspace.get("root_path") or "")

    resolved_route = str(route or "").strip()
    resolved_lane = str(lane or "").strip()
    if not resolved_route or not resolved_lane:
        sitemap = workspace.get("sitemap") if isinstance(workspace.get("sitemap"), dict) else {}
        for node in sitemap.get("nodes") or []:
            if not isinstance(node, dict):
                continue
            if str(node.get("id") or "") == sid or str(node.get("screen_id") or "") == sid:
                if not resolved_route:
                    resolved_route = str(node.get("route") or "").strip()
                if not resolved_lane:
                    resolved_lane = str(node.get("lane") or node.get("auth_zone") or "public").strip()
                break
    if not resolved_lane:
        resolved_lane = "backend" if resolved_route.startswith("/admin") else "public"

    archive_before_shot(folder, sid, root_path)
    shot_res = capture_interface_shot(
        workspace_id,
        screen_id=sid,
        route=resolved_route,
        lane=resolved_lane,
        force=True,
    )
    elements: list[dict] = []
    try:
        from distr.core.planning import dom_inspector
        el_map = dom_inspector.workspace_element_map(workspace_id, sid)
        if isinstance(el_map, dict) and isinstance(el_map.get("elements"), list):
            elements = el_map["elements"]
    except Exception:
        logger.debug("Diff recapture: element map load skipped", exc_info=True)

    before_avail = has_before_shot(folder, sid, root_path)
    base_img = _image_url(workspace_id, sid)
    return {
        "screen_id": sid,
        "before_available": before_avail,
        "before_url": f"{base_img}/before" if before_avail else "",
        "after_url": shot_res.get("image") or "",
        "health": shot_res.get("health") or {},
        "elements": elements,
        "captured_at": shot_res.get("captured_at") or "",
        "reason": shot_res.get("reason") or "",
    }


# Viewport capture: 1440x900 at retina scale, settled page, no interactive dismissals.
_SHOT_VIEWPORT = {"width": 1440, "height": 900}
_SHOT_SCALE = 2
_SHOT_GOTO_MS = 15000
_SHOT_STEP_MS = 8000
_SHOT_SETTLE_MS = 800
_SHOT_PAGE_MS = 25000
_SHOT_LOADERS = ".spinner, .loading, [aria-busy=true], .skeleton, .spinner-border, .loader"
_SHOT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_SHOT_STEALTH = (
    "Object.defineProperty(navigator, 'webdriver', { get: () => undefined });"
)
_PAYMENT_HOST_MARKERS = ("payfast", "yoco", "paypal.com", "payu.co", "peachpayments")



def _is_payment_url(url: str) -> bool:
    host = (urlparse(str(url or "")).hostname or "").lower()
    return any(marker in host for marker in _PAYMENT_HOST_MARKERS)


def _origin(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}"


def _shot_remaining(deadline: float) -> int:
    return max(300, int((deadline - time.monotonic()) * 1000))


def _wait_for_shot(page, deadline: float) -> None:
    """Settle a loaded page before capture. Never dismisses interactive UI."""
    try:
        page.wait_for_load_state("networkidle", timeout=min(_SHOT_STEP_MS, _shot_remaining(deadline)))
    except Exception:
        pass
    try:
        page.evaluate("() => document.fonts.ready", timeout=min(_SHOT_STEP_MS, _shot_remaining(deadline)))
    except Exception:
        pass
    try:
        page.wait_for_function(
            "() => [...document.images].every((img) => img.complete)",
            timeout=min(_SHOT_STEP_MS, _shot_remaining(deadline)),
        )
    except Exception:
        pass
    try:
        page.wait_for_function(
            """(sel) => [...document.querySelectorAll(sel)].every((el) => {
                const st = getComputedStyle(el);
                return st.display === 'none' || st.visibility === 'hidden'
                    || st.opacity === '0' || el.getClientRects().length === 0;
            })""",
            _SHOT_LOADERS,
            timeout=min(_SHOT_STEP_MS, _shot_remaining(deadline)),
        )
    except Exception:
        pass
    page.wait_for_timeout(min(_SHOT_SETTLE_MS, _shot_remaining(deadline)))


def _prepare_shot_page(context, allowed_hosts):
    page = context.new_page()

    def _on_route(route):
        if _is_payment_url(route.request.url):
            route.abort()
            return
        # A screenshot only reads: nothing the page tries to POST, PUT or DELETE is sent.
        if route.request.method not in ("GET", "HEAD", "OPTIONS"):
            route.abort()
            return
        route.continue_()

    page.route("**/*", _on_route)

    def _on_frame(frame):
        try:
            frame_url = frame.url
        except Exception:
            return
        if _is_payment_url(frame_url):
            try:
                page.go_back(wait_until="domcontentloaded", timeout=3000)
            except Exception:
                pass

    page.on("framenavigated", _on_frame)
    return page


def _open_shot_url(page, url: str, allowed_hosts: set[str], deadline: float):
    """Warm up via the site home, then open the target. Never follows payment providers."""
    origin = _origin(url)
    target_path = urlparse(url).path or "/"
    if target_path not in {"/", ""}:
        try:
            page.goto(origin + "/", wait_until="domcontentloaded",
                      timeout=min(_SHOT_GOTO_MS, _shot_remaining(deadline)))
        except Exception:
            pass
        if page.url and not _clean_url(page.url, allowed_hosts) and not _is_payment_url(page.url):
            raise ValueError("The page left the project.")
        if _is_payment_url(page.url):
            raise ValueError("Aborted navigation to a payment provider.")
    response = page.goto(url, wait_until="load", timeout=min(_SHOT_GOTO_MS, _shot_remaining(deadline)))
    if _is_payment_url(page.url):
        raise ValueError("Aborted navigation to a payment provider.")
    if not _clean_url(page.url, allowed_hosts):
        raise ValueError("The page left the project.")
    if response is not None and response.status >= 400:
        raise ValueError(f"The page returned {response.status}.")
    try:
        page.wait_for_function(
            r"""() => performance.getEntriesByType('resource').some((e) =>
                /\/api\//.test(e.name) && (!e.responseStatus || e.responseStatus < 500)
            )""",
            timeout=min(6000, _shot_remaining(deadline)),
        )
    except Exception:
        pass
    return response


def _browser_env() -> dict[str, str]:
    """The app's environment without DYLD_* overrides, which stop Firefox from loading its own NSS."""
    return {key: value for key, value in os.environ.items() if not key.startswith("DYLD_")}


def capture_session_path(project_id: int) -> Path:
    """A signed-in browser state (Playwright storage state) for a project's local pages, if one was saved.

    Kept outside the project folder so a session never lands in its repository."""
    return Path.home() / ".decisions" / "capture-sessions" / f"project-{int(project_id)}.json"


_LOGIN_FORM = "input[type=password]"


def _same_page(page, url: str) -> bool:
    """The page stayed where it was asked to go and is not a login form standing in for it."""
    wanted = (urlparse(url).path or "/").rstrip("/") or "/"
    landed = (urlparse(page.url).path or "/").rstrip("/") or "/"
    if landed != wanted:
        return False
    try:
        return not page.locator(_LOGIN_FORM).count() or any(word in wanted for word in ("login", "register", "password", "sign"))
    except Exception:
        return True


def _grab(url: str, dest: Path, allowed_hosts: set[str], storage_state: str | None = None) -> dict:
    """Capture one page with headless Firefox. Returns the page's rendered-DOM cue ({} if unreadable).

    ``storage_state`` signs the page in (local synthetic sessions only), so pages behind a login are
    captured as themselves instead of as the login page."""
    from playwright.sync_api import sync_playwright

    if not _clean_url(url, allowed_hosts):
        raise ValueError("Refusing a page outside the project.")
    dest.parent.mkdir(parents=True, exist_ok=True)
    last_error = None
    cue: dict = {}
    for attempt in range(2):
        with sync_playwright() as playwright:
            browser = playwright.firefox.launch(headless=True, env=_browser_env())
            try:
                # Signed out first: a public page is captured as a visitor sees it. Only when the page
                # sends a visitor elsewhere (a login) is it reopened with the saved session.
                for state in (None, storage_state) if storage_state else (None,):
                    context = browser.new_context(
                        viewport=dict(_SHOT_VIEWPORT),
                        device_scale_factor=_SHOT_SCALE,
                        user_agent=_SHOT_UA,
                        locale="en-ZA",
                        **({"storage_state": state} if state else {}),
                    )
                    context.add_init_script(_SHOT_STEALTH)
                    page = _prepare_shot_page(context, allowed_hosts)
                    console_errors: list[str] = []
                    failed_requests = [0]

                    def _on_console(msg):
                        try:
                            if msg.type == "error":
                                console_errors.append(str(msg.text or "")[:200])
                        except Exception:
                            pass

                    def _on_pageerror(err):
                        console_errors.append(str(err or "")[:200])

                    def _on_reqfail(_req):
                        failed_requests[0] += 1

                    def _on_resp(resp):
                        try:
                            if resp.status >= 400:
                                failed_requests[0] += 1
                        except Exception:
                            pass

                    page.on("console", _on_console)
                    page.on("pageerror", _on_pageerror)
                    page.on("requestfailed", _on_reqfail)
                    page.on("response", _on_resp)

                    deadline = time.monotonic() + (_SHOT_PAGE_MS / 1000)
                    response = _open_shot_url(page, url, allowed_hosts, deadline)
                    _wait_for_shot(page, deadline)
                    if state or not storage_state or _same_page(page, url):
                        break
                    context.close()
                # Full-page PNG so Final render matches the full scrollable Stencil layout height.
                page.screenshot(path=str(dest), type="png", full_page=True)
                mobile_overflow = False
                try:
                    page.set_viewport_size({"width": 390, "height": 844})
                    page.wait_for_timeout(450)
                    try:
                        mobile_overflow = bool(page.evaluate("() => document.documentElement.scrollWidth > window.innerWidth + 2"))
                    except Exception:
                        mobile_overflow = False
                    page.screenshot(path=str(dest.with_name(f"{dest.stem}.phone.png")), type="png", full_page=True)
                except Exception:
                    logger.debug("Interface shot: phone screenshot skipped", exc_info=True)
                finally:
                    try:
                        page.set_viewport_size(dict(_SHOT_VIEWPORT))
                    except Exception:
                        pass
                harvested_hrefs: list[str] = []
                try:
                    raw_hrefs = page.evaluate("() => [...document.querySelectorAll('a[href]')].slice(0, 400).map((a) => a.getAttribute('href') || '')")
                    if isinstance(raw_hrefs, list):
                        harvested_hrefs = [str(item) for item in raw_hrefs if isinstance(item, str)]
                except Exception:
                    harvested_hrefs = []
                status_code = int(response.status) if response is not None and getattr(response, "status", None) else 200
                redirected_to_login = not _same_page(page, url)
                health_info = {
                    "status_code": status_code,
                    "redirected_to_login": redirected_to_login,
                    "console_errors": {
                        "count": len(console_errors),
                        "messages": console_errors[:5],
                    },
                    "failed_requests": int(failed_requests[0]),
                    "mobile_overflow": mobile_overflow,
                    "concrete_url": str(page.url or url),
                    "role": "authenticated" if state else "guest",
                    "state": "default",
                    "viewport": dict(_SHOT_VIEWPORT),
                    "source": "local" if _host(url) in _LOCAL_HOSTS else "live",
                }
                try:
                    from distr.core.planning.dom_cues import _JS_READ, _normalise

                    cue = _normalise(page.evaluate(_JS_READ))
                except Exception:
                    logger.debug("Interface shot: rendered cues not read", exc_info=True)
                    cue = {}
                try:
                    # After the screenshot: the layout read resizes the page to phone width and back.
                    from distr.core.planning import layout_probe

                    raw = layout_probe.read_page(page)
                    layouts = layout_probe.stored_layouts(
                        raw, route=urlparse(url).path or "/", origin=_origin(url))
                    try:
                        from distr.core.planning import base_style

                        look = base_style.summarise(raw)
                        if look:
                            cue = {**cue, "_style": look}
                    except Exception:
                        logger.debug("Interface shot: style not summarised", exc_info=True)
                    if layouts:
                        cue = {**cue, "_layouts": layouts,
                               "_layout_meta": {"vw": raw["desktop"].get("vw"), "ph": raw["desktop"].get("ph"),
                                                "phone": bool(raw.get("mobile", {}).get("records"))}}
                except Exception:
                    logger.debug("Interface shot: layout not read", exc_info=True)
                try:
                    from distr.core.planning import controls as page_controls

                    found = page_controls.read_controls(page, url, response)
                    if found:
                        cue = {**cue, "_controls": found}
                except Exception:
                    logger.debug("Interface shot: controls not read", exc_info=True)
                try:
                    from distr.core.planning import dom_inspector

                    raw_el_map = page.evaluate(dom_inspector.JS_EXTRACT_ELEMENTS)
                    if isinstance(raw_el_map, dict) and raw_el_map.get("elements"):
                        cue = {**cue, "_elements": dom_inspector.normalize_element_map(raw_el_map)}
                except Exception:
                    logger.debug("Interface shot: DOM elements not read", exc_info=True)
                cue = {**cue, "_health": health_info, "_harvested_hrefs": harvested_hrefs}
                last_error = None
                break
            except Exception as exc:
                last_error = exc
                logger.info("Interface shot attempt %s failed: %s", attempt + 1, exc)
            finally:
                browser.close()
        if last_error is None:
            break
    if last_error is not None:
        raise last_error
    return cue


def _clear_shot_files(directory: Path) -> int:
    """Delete screenshot PNG/JPEG/WebP files and their sidecar JSON in planning/.

    Never touches iface-layout.json, wire documents, or other plan files.
    """
    if not directory.is_dir():
        return 0
    cleared = 0
    skip = {"iface-layout"}
    for path in list(directory.iterdir()):
        if not path.is_file():
            continue
        stem = path.stem
        if stem in skip or not _SCREEN.fullmatch(stem):
            continue
        if path.suffix.lower() in _IMAGE:
            meta = _meta_path(path)
            path.unlink(missing_ok=True)
            if meta.is_file():
                meta.unlink(missing_ok=True)
            cleared += 1
        elif path.suffix.lower() == ".json":
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, UnicodeError):
                continue
            if isinstance(data, dict) and (data.get("captured_at") or data.get("screen_id") or data.get("url")):
                if not any((directory / f"{stem}{ext}").is_file() for ext in _IMAGE):
                    path.unlink(missing_ok=True)
                    cleared += 1
    return cleared


def clear_interface_shots(workspace_id: int) -> dict:
    """Remove cached page screenshots from the project's planning/ folder."""
    workspace, project = _load(workspace_id)
    root_path = str(workspace.get("root_path") or "")
    folder = _planning_dir(project.folder_location or "", root_path)
    cleared = _clear_shot_files(folder)
    return {"cleared": cleared, "saved": []}


def shot_payload(cue: dict, *, url: str, screen_id: str, wire_hash: str, stamp: str, health: dict | None = None) -> dict:
    """The sidecar JSON saved beside a page image: its cues, layout tiers, controls, health and look."""
    payload: dict = {"captured_at": stamp, "url": url, "screen_id": screen_id, "wire_hash": wire_hash}
    cue_health = None
    if cue:
        cue = dict(cue)
        cue.pop("_harvested_hrefs", None)
        cue.pop("_elements", None)
        cue_health = cue.pop("_health", None)
        style_found = cue.pop("_style", None)
        if style_found:
            payload["style"] = style_found
        controls_found = cue.pop("_controls", None)
        if controls_found:
            payload["controls"] = controls_found
        layouts = cue.pop("_layouts", None)
        layout_meta = cue.pop("_layout_meta", None)
        if layouts:
            payload["layouts"] = layouts
            payload["layout"] = {**(layout_meta or {}), "captured_at": stamp}
        if cue:
            payload["cues"] = cue
    merged_health = health if isinstance(health, dict) else (cue_health if isinstance(cue_health, dict) else None)
    if merged_health:
        raw_console = merged_health.get("console_errors")
        if isinstance(raw_console, dict):
            console_obj = {
                "count": int(raw_console.get("count") or 0),
                "messages": [str(m)[:200] for m in (raw_console.get("messages") or [])[:5]],
            }
        elif isinstance(raw_console, list):
            console_obj = {
                "count": len(raw_console),
                "messages": [str(m)[:200] for m in raw_console[:5]],
            }
        else:
            console_obj = {"count": int(raw_console or 0), "messages": []}
        payload["health"] = {
            "status_code": int(merged_health.get("status_code") or 200),
            "redirected_to_login": bool(merged_health.get("redirected_to_login")),
            "console_errors": console_obj,
            "failed_requests": int(merged_health.get("failed_requests") or 0),
            "mobile_overflow": bool(merged_health.get("mobile_overflow")),
            "concrete_url": str(merged_health.get("concrete_url") or url),
            "captured_at": str(merged_health.get("captured_at") or stamp),
            "role": str(merged_health.get("role") or "unknown"),
            "state": str(merged_health.get("state") or "default"),
            "viewport": merged_health.get("viewport") or dict(_SHOT_VIEWPORT),
            "source": str(merged_health.get("source") or ("local" if _host(url) in _LOCAL_HOSTS else "live")),
        }
    payload["identity"] = evaluate_shot_identity(screen_id, payload)
    return payload


def capture_interface_shot(workspace_id: int, *, screen_id: str, route: str, lane: str, force: bool = False) -> dict:
    """Return a saved image, capture one page, or explain why it was skipped."""
    if not _SCREEN.fullmatch(str(screen_id or "")):
        raise ValueError("Invalid page id.")
    workspace, project = _load(workspace_id)
    root_path = str(workspace.get("root_path") or "")
    folder = project.folder_location or ""
    targets = _targets_for(project)
    saved = _find_saved(folder, screen_id, root_path)
    hashes = _wire_hashes(workspace)
    meta = _read_meta(saved) if saved is not None else {}
    expected = hashes.get(screen_id)
    capture_cfg = load_capture_config(folder, root_path)
    plan = capture_plan(
        targets, lane=str(lane or ""), route=str(route or ""),
        saved=saved is not None, force=bool(force),
        sample_params=capture_cfg.get("sample_params"),
        harvested_routes=capture_cfg.get("harvested_routes"),
    )
    image = _image_url(workspace_id, screen_id)
    captured_at = str(meta.get("captured_at") or "")
    stale = bool(expected and meta.get("wire_hash") and meta.get("wire_hash") != expected)
    if plan["action"] == "grab" and saved is None and not force:
        recent = _recent_attempt(workspace_id, screen_id)
        if recent is not None:
            return {"image": "", "reason": str(recent.get("reason") or "The page did not load."),
                    "captured_at": "", "current": False}
    if plan["action"] == "read":
        return {"image": image, "reason": "", "captured_at": captured_at, "current": True, "health": meta.get("health") or {}}
    if plan["action"] != "grab":
        return {"image": image if saved is not None else "", "reason": plan["reason"],
                "captured_at": captured_at, "current": False}
    dest = _planning_dir(folder, root_path) / f"{screen_id}.png"
    allowed = set(_LOCAL_HOSTS)
    if targets.get("production_url"):
        allowed.add(_host(targets["production_url"]))
    session = capture_session_path(project.id)
    local = _host(plan["url"]) in _LOCAL_HOSTS
    try:
        cue = _grab(plan["url"], dest, allowed, str(session) if local and session.is_file() else None)
    except Exception as exc:
        logger.info("Interface shot skipped: %s", exc)
        if saved is not None:
            return {"image": image, "reason": "", "captured_at": captured_at, "current": not stale}
        reason = "The page did not load from the running project or production site."
        _record_attempt(workspace_id, screen_id, reason)
        return {"image": "", "reason": reason, "captured_at": "", "current": False}
    _record_attempt(workspace_id, screen_id, None)
    # Harvest concrete links from this captured page for any parameterized routes in the sitemap.
    harvested_hrefs = cue.get("_harvested_hrefs") if isinstance(cue, dict) else None
    if harvested_hrefs:
        sitemap_nodes = (workspace.get("sitemap") or {}).get("nodes") or []
        all_routes = [str(n.get("route") or "") for n in sitemap_nodes if n.get("route")]
        param_routes = [r for r in all_routes if ":" in normalize_param_route(r)]
        static_routes = {normalize_param_route(r) for r in all_routes if ":" not in normalize_param_route(r)}
        newly_harvested = harvest_concrete_links(harvested_hrefs, param_routes, static_routes=static_routes)
        if newly_harvested:
            merged_harvest = {**(capture_cfg.get("harvested_routes") or {}), **newly_harvested}
            if merged_harvest != (capture_cfg.get("harvested_routes") or {}):
                try:
                    save_capture_config(folder, {**capture_cfg, "harvested_routes": merged_harvest}, root_path)
                except OSError:
                    logger.debug("Interface shot: harvested routes not persisted", exc_info=True)
    stamp = datetime.now(timezone.utc).isoformat()
    raw_elements = cue.get("_elements") if isinstance(cue, dict) else None
    if isinstance(raw_elements, dict):
        try:
            from distr.core.planning import dom_inspector

            page_source = dom_inspector._page_source_file_for_screen(workspace, screen_id)
            dom_inspector.save_element_map(folder, screen_id, raw_elements, root_path, source_file=page_source)
        except Exception:
            logger.debug("Interface shot: DOM element map not persisted", exc_info=True)
    payload = shot_payload(cue, url=plan["url"], screen_id=screen_id, wire_hash=expected or "", stamp=stamp)
    _write_meta(dest, payload)
    ident = payload.get("identity") or evaluate_shot_identity(screen_id, payload)
    if ident.get("quarantined"):
        svg_path, meta_path = _pencil_thumb_meta_path(folder, root_path, screen_id)
        if _pencil_scene_path(folder, root_path, screen_id) is None:
            svg_path.unlink(missing_ok=True)
            meta_path.unlink(missing_ok=True)
    return {
        "image": image if ident.get("valid", True) else "",
        "reason": ident.get("quarantine_reason") or "",
        "captured_at": stamp,
        "current": bool(ident.get("valid", True)),
        "quarantined": bool(ident.get("quarantined")),
        "quarantine_reason": str(ident.get("quarantine_reason") or ""),
        "identity": ident,
        "health": payload.get("health") or {},
    }


def interface_shot_stencil(workspace_id: int, screen_id: str) -> dict:
    """Return the captured screenshot URL and richest probed layout-v2 stencil for one screen."""
    if not _SCREEN.fullmatch(str(screen_id or "")):
        raise ValueError("Invalid page id.")
    folder, root_path = _workspace_dirs(workspace_id)
    saved = _find_saved(folder, screen_id, root_path)
    if saved is None:
        return {
            "screen_id": screen_id,
            "image": "",
            "captured_at": "",
            "url": "",
            "has_stencil": False,
            "stencil_source": "",
            "layout": {},
        }
    meta = _read_meta(saved)
    layouts = meta.get("layouts") if isinstance(meta.get("layouts"), dict) else {}
    stencil_lines: list[str] = []
    if layouts:
        from distr.core.planning.layout_probe import sanitize_lines

        for tier in sorted(layouts.keys(), key=lambda k: int(k) if str(k).isdigit() else 0, reverse=True):
            cleaned = sanitize_lines(layouts.get(tier))
            if cleaned:
                stencil_lines = cleaned
                break
    if stencil_lines and f" id={screen_id}" not in stencil_lines[0]:
        first = stencil_lines[0]
        if " route=" in first:
            first = first.replace(" route=", f" id={screen_id} route=", 1)
        else:
            first = f"{first} id={screen_id}"
        stencil_lines = [first, *stencil_lines[1:]]
    phone_file = saved.with_name(f"{saved.stem}.phone.png")
    landmarks = [
        kind for kind in ("header", "nav", "sidebar", "main", "grid", "form", "footer")
        if any(re.match(rf"^\s*{kind}\b", ln) for ln in stencil_lines[1:])
    ]
    fidelity = {
        "nodes": max(0, len(stencil_lines) - 1),
        "landmarks": landmarks,
        "has_phone": phone_file.is_file(),
    } if stencil_lines else {}
    before_avail = has_before_shot(folder, screen_id, root_path)
    base_img = _image_url(int(workspace_id), screen_id)
    return {
        "screen_id": screen_id,
        "image": base_img,
        "phone_image": (base_img + "?phone=1") if phone_file.is_file() else "",
        "before_available": before_avail,
        "before_url": (base_img + "/before") if before_avail else "",
        "captured_at": str(meta.get("captured_at") or ""),
        "url": str(meta.get("url") or ""),
        "has_stencil": bool(stencil_lines),
        "stencil_source": "\n".join(stencil_lines) + ("\n" if stencil_lines else ""),
        "layout": meta.get("layout") if isinstance(meta.get("layout"), dict) else {},
        "fidelity": fidelity,
    }


def _layout_path(workspace: dict, project) -> Path:
    return _planning_dir(project.folder_location or "", str(workspace.get("root_path") or "")) / _LAYOUT_FILE


def _clean_layout(nodes) -> dict[str, dict]:
    out = {}
    if not isinstance(nodes, dict) or len(nodes) > 400:
        return out
    for key, value in nodes.items():
        if not _SCREEN.fullmatch(str(key or "")) or not isinstance(value, dict):
            continue
        try:
            x = float(value.get("x"))
            y = float(value.get("y"))
        except (TypeError, ValueError):
            continue
        if not (abs(x) < 100_000 and abs(y) < 100_000):
            continue
        out[str(key)] = {"x": round(x, 2), "y": round(y, 2), "pinned": True}
        if len(out) >= 200:
            break
    return out


_NOTE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def _clean_notes(notes) -> list[dict]:
    if not isinstance(notes, list) or len(notes) > 400:
        return []
    out = []
    seen = set()
    for value in notes:
        if not isinstance(value, dict) or len(out) >= 200:
            continue
        note_id = str(value.get("id") or "")
        text = str(value.get("text") or "").replace("\r\n", "\n").replace("\r", "\n").strip()[:2000]
        if not _NOTE_ID.fullmatch(note_id) or not text or note_id in seen:
            continue
        try:
            x = float(value.get("x"))
            y = float(value.get("y"))
        except (TypeError, ValueError):
            continue
        if not (abs(x) < 100_000 and abs(y) < 100_000):
            continue
        seen.add(note_id)
        out.append({"id": note_id, "text": text, "x": round(x, 2), "y": round(y, 2)})
    return out


def interface_layout(workspace_id: int) -> dict:
    """Pinned card positions and sticky notes stored in planning/iface-layout.json."""
    folder, root_path = _workspace_dirs(workspace_id)
    path = _planning_dir(folder, root_path) / _LAYOUT_FILE
    if not path.is_file():
        return {"nodes": {}, "notes": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError):
        return {"nodes": {}, "notes": []}
    nodes = data.get("nodes") if isinstance(data, dict) else {}
    notes = data.get("notes") if isinstance(data, dict) else []
    return {"nodes": _clean_layout(nodes), "notes": _clean_notes(notes)}


def save_interface_layout(workspace_id: int, nodes: dict, notes=None) -> dict:
    """Replace the pinned-position file. Does not rewrite plan documents."""
    folder, root_path = _workspace_dirs(workspace_id)
    clean = _clean_layout(nodes)
    path = _planning_dir(folder, root_path) / _LAYOUT_FILE
    if notes is None and path.is_file():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
            notes = existing.get("notes") if isinstance(existing, dict) else []
        except (OSError, json.JSONDecodeError, UnicodeError):
            notes = []
    clean_notes = _clean_notes(notes)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({"v": 1, "nodes": clean, "notes": clean_notes}, indent=2, sort_keys=True) + "\n"
    staged = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix=".iface-layout-", delete=False) as stream:
            staged = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staged, path)
        staged = None
    finally:
        if staged is not None and staged.exists():
            staged.unlink()
    return {"nodes": clean, "notes": clean_notes}

def capture_page_state(browser, job, destination, *, allowed_origins, fixture=None):
    """Stage a Phase 2 result without replacing current interface shots or sessions."""
    from .state_capture import capture
    return capture(browser, job, Path(destination), allowed_origins, fixture)

