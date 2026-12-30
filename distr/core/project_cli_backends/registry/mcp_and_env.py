"""Project CLI backend registry module: mcp_and_env."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
from typing import Any, Callable, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from distr.core.project_cli_backends.base import (
    BackendStatus,
    BackendTaskResult,
    EventCallback,
    ProjectCliBackend,
    ProjectTask,
)

from ._runtime import reg as _reg

logger = logging.getLogger("distr.core.project_cli_backends.registry")


def _decisions_api_base() -> str:
    from distr.core.web_runtime import get_local_web_base_url

    return (os.environ.get("DECISIONS_API_BASE") or get_local_web_base_url()).rstrip("/")


def _internal_api_token() -> str:
    try:
        from distr.gui.web.security import get_internal_api_token

        return get_internal_api_token()
    except Exception:
        return (os.environ.get("DECISIONSAI_INTERNAL_API_TOKEN") or "").strip()


def _with_internal_token(url: str) -> str:
    token = _internal_api_token()
    if not token:
        return url
    parts = urlsplit(url)
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    query.setdefault("internal_token", token)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _workflow_callback_env(task: ProjectTask) -> dict[str, str]:
    if not task.workflow_id or not task.run_id:
        return {}
    return {
        "DECISIONS_CALLBACK_URL": (
            f"{_decisions_api_base()}/api/workflows/{int(task.workflow_id)}/runs/"
            f"{int(task.run_id)}/codex-events"
        ),
        # The reporters read this directly, so the URL can be passed in argv.
        "DECISIONSAI_INTERNAL_API_TOKEN": _internal_api_token(),
    }


def _enriched_cli_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Return subprocess env with standard user/Homebrew/Pi tool directories guaranteed on PATH.

    Detached macOS launches (Dock / osascript / launchd) frequently start with a
    minimal PATH lacking /opt/homebrew/bin (where node lives) or ~/.pi/agent/bin,
    which causes managed CLI shims like Pi to fail with exit code 127.
    """
    env = dict(os.environ)
    if extra:
        env.update(extra)
    home = os.path.expanduser("~")
    existing_path = env.get("PATH", "")
    parts = [p for p in existing_path.split(os.pathsep) if p]
    seen = set(parts)
    preferred = [
        os.path.join(home, ".pi", "agent", "bin"),
        os.path.join(home, ".local", "share", "pi-node", "current", "bin"),
        os.path.join(home, ".local", "bin"),
        os.path.join(home, "bin"),
        "/opt/homebrew/bin",
        "/opt/homebrew/sbin",
        "/usr/local/bin",
        "/usr/local/sbin",
    ]
    if os.name == "nt":
        # Official Antigravity CLI (agy) install location on Windows.
        local_app_data = env.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
        preferred.append(os.path.join(local_app_data, "agy", "bin"))
    for directory in preferred:
        if directory not in seen and os.path.isdir(directory):
            parts.append(directory)
            seen.add(directory)
    env["PATH"] = os.pathsep.join(parts)
    return env


def _is_venv(path: Path) -> bool:
    return (path / "pyvenv.cfg").is_file() and (path / ("Scripts" if os.name == "nt" else "bin")).is_dir()


def project_venv_for_worker(folder: str | None = None) -> Path | None:
    """Find the Python venv a project-CLI worker should use.

    Order: a venv inside the worker folder (or its parents up to the git root),
    the venv Decisions itself runs in, then the known Decisions venv
    (~/.virtualenvs/decisions). Returns None when none exists.
    """
    import sys

    candidates: list[Path] = []
    if folder:
        try:
            start = Path(folder).resolve()
        except OSError:
            start = None
        if start is not None:
            for current in (start, *start.parents):
                candidates.extend([current / ".venv", current / "venv"])
                if (current / ".git").exists():
                    break
    if Path(sys.prefix) != Path(getattr(sys, "base_prefix", sys.prefix)):
        candidates.append(Path(sys.prefix))
    candidates.append(Path(os.path.expanduser("~")) / ".virtualenvs" / "decisions")
    for candidate in candidates:
        if _is_venv(candidate):
            return candidate
    return None


def apply_project_venv(env: dict[str, str], folder: str | None = None) -> dict[str, str]:
    """Put the project venv's bin directory first on PATH and set VIRTUAL_ENV."""
    venv = project_venv_for_worker(folder)
    if venv is None:
        return env
    bin_dir = str(venv / ("Scripts" if os.name == "nt" else "bin"))
    parts = [p for p in str(env.get("PATH", "")).split(os.pathsep) if p and p != bin_dir]
    env["PATH"] = os.pathsep.join([bin_dir, *parts])
    env["VIRTUAL_ENV"] = str(venv)
    return env


def worker_test_command(folder: str | None = None) -> str:
    venv = project_venv_for_worker(folder)
    if venv is None:
        return "python -m pytest"
    python = venv / ("Scripts" if os.name == "nt" else "bin") / ("python.exe" if os.name == "nt" else "python")
    return f"{python} -m pytest"


def _first_executable(candidates: list[str]) -> Optional[str]:
    search_path = _enriched_cli_env().get("PATH")
    for candidate in candidates:
        found = shutil.which(candidate, path=search_path)
        if found:
            return found
    return None


def _version_for(path: Optional[str], args: list[str] | None = None) -> Optional[str]:
    if not path:
        return None
    try:
        result = subprocess.run(
            [path] + (args or ["--version"]),
            capture_output=True,
            text=True,
            timeout=5,
        )
        text = (result.stdout or result.stderr or "").strip()
        return text.splitlines()[0] if text else None
    except Exception:
        return None


def _cursor_api_key() -> str:
    """Resolve Cursor API key from env or Decisions settings."""
    env_key = (os.environ.get("CURSOR_API_KEY") or "").strip()
    if env_key:
        return env_key
    try:
        from distr.core.settings import load_settings_from_db

        settings = load_settings_from_db() or {}
        return (settings.get("cursor_key") or "").strip()
    except Exception:
        return ""


def _cursor_auth_ready(path: Optional[str]) -> bool:
    if _reg()._cursor_api_key():
        return True
    if not path:
        return False
    try:
        result = subprocess.run(
            [path, "status"],
            capture_output=True,
            text=True,
            timeout=8,
        )
        text = f"{result.stdout or ''}\n{result.stderr or ''}".lower()
        if "not logged in" in text or "authentication required" in text:
            return False
        if "logged in" in text or "authenticated" in text:
            return True
        return result.returncode == 0 and "login" not in text
    except Exception:
        return False


def _emit(on_event: Optional[EventCallback], event: dict[str, Any]) -> None:
    if not on_event:
        return
    try:
        on_event(event)
    except Exception:
        pass


def _compact_cli_output(output: str, limit: int = 6000) -> str:
    """Keep useful CLI output while avoiding huge warning preambles."""
    text = (output or "").strip()
    if len(text) <= limit:
        return text
    marker_budget = 80
    head_len = min(1200, max(200, limit // 4))
    tail_len = max(200, limit - head_len - marker_budget)
    head = text[:head_len].rstrip()
    tail = text[-tail_len:].lstrip()
    omitted = len(text) - len(head) - len(tail)
    return f"{head}\n\n[... omitted {omitted} chars of CLI output ...]\n\n{tail}"


def _preferred_model_error(errors: list[str]) -> str:
    """Prefer the provider failure a human can act on over downstream parser noise."""
    clean = [str(value or "").strip() for value in errors if str(value or "").strip()]
    if not clean:
        return ""
    actionable_markers = (
        "429",
        "rate limit",
        "quota",
        "credit",
        "insufficient",
        "unauthorized",
        "authentication",
        "forbidden",
        "model unavailable",
        "provider unavailable",
    )
    for value in reversed(clean):
        if any(marker in value.lower() for marker in actionable_markers):
            return value
    return clean[-1]


class _BoundedCliOutput:
    """Retain useful CLI evidence without allowing chatty workers to exhaust RAM."""

    def __init__(self, *, head_limit: int = 12_000, tail_limit: int = 120_000) -> None:
        self.head_limit = max(0, int(head_limit))
        self.tail_limit = max(0, int(tail_limit))
        self._head = ""
        self._tail = ""
        self._seen = 0

    def append(self, value: str) -> None:
        text = str(value or "")
        if not text:
            return
        self._seen += len(text)
        if len(self._head) < self.head_limit:
            missing = self.head_limit - len(self._head)
            self._head += text[:missing]
            text = text[missing:]
        if text and self.tail_limit:
            self._tail = (self._tail + text)[-self.tail_limit :]

    def render(self) -> str:
        retained = len(self._head) + len(self._tail)
        omitted = max(0, self._seen - retained)
        if not omitted:
            return f"{self._head}{self._tail}"
        return (
            f"{self._head}\n\n"
            f"[... omitted {omitted} chars while bounding live CLI output ...]\n\n"
            f"{self._tail}"
        )


# --- Development-agent tools for non-Pi harnesses (per-run stdio MCP bridge) ---
DEV_MCP_SERVER_NAME = "decisions_dev"
_CURSOR_DEV_MCP_ENV = "DECISIONS_CURSOR_DEV_MCP"  # default on; "off" disables the temp <folder>/.cursor/mcp.json


def _dev_tools_enabled(task: ProjectTask) -> bool:
    """Development turns only; never tool-less, proposal or opted-out turns.

    Read-only / plan turns still get Decisions tools, but only the read-only
    subset (see :data:`READ_ONLY_DEV_TOOLS`, including ``gmail_search``).
    """
    opts = task.adapter_options or {}
    return (
        task.origin == "development"
        and not opts.get("disable_tools")
        and not opts.get("proposal_only")
        and not opts.get("disable_dev_media_tools")
        and not opts.get("disable_dev_agent_tools")
    )


def _dev_tool_env(task: ProjectTask) -> dict[str, str]:
    """Non-secret per-run env for the dev tools (no tokens, ever)."""
    from distr.core.workflow.dev_agent_tools import _READONLY_ENV

    env = {
        "DECISIONS_DEV_AGENT_TOOLS": "1",
        "DECISIONS_PROJECT_FOLDER": str(task.folder or ""),
        "PYTHONPATH": str(Path(__file__).resolve().parents[4]),
        _READONLY_ENV: "1" if (task.adapter_options or {}).get("read_only_expected") else "0",
    }
    if task.chat_id:
        env["DECISIONS_CHAT_ID"] = str(int(task.chat_id))
    db_dir = os.environ.get("DECISIONS_DB_DIR")
    if db_dir:
        env["DECISIONS_DB_DIR"] = db_dir
    return env


def _enabled_dev_tool_names(task: ProjectTask) -> set[str]:
    """Names the worker can actually call for this turn."""
    if not _reg()._dev_tools_enabled(task):
        return set()
    from distr.core.workflow.dev_agent_tools import exposed_tools

    return set(exposed_tools(readonly=bool((task.adapter_options or {}).get("read_only_expected"))))


def _missing_required_tools_error(task: ProjectTask) -> str:
    """Plain failure when a required tool was never exposed in this session."""
    required = [
        str(name).strip()
        for name in ((task.adapter_options or {}).get("required_tools") or [])
        if str(name).strip()
    ]
    if not required:
        return ""
    available = _enabled_dev_tool_names(task)
    missing = [name for name in required if name not in available]
    if not missing:
        return ""
    if len(missing) == 1:
        return f"Required tool {missing[0]} was not available in this session."
    return "Required tools were not available in this session: " + ", ".join(missing) + "."


def _dev_mcp_server_spec(task: ProjectTask) -> dict[str, Any]:
    import sys as _sys

    return {
        "command": _sys.executable,
        "args": ["-m", "distr.core.workflow.dev_agent_mcp"],
        "env": _reg()._dev_tool_env(task),
    }


def _toml_str(value: str) -> str:
    return json.dumps(str(value))  # JSON string escaping is valid TOML basic-string escaping


def _codex_dev_mcp_args(task: ProjectTask) -> list[str]:
    spec = _dev_mcp_server_spec(task)
    key = f"mcp_servers.{DEV_MCP_SERVER_NAME}"
    env_toml = "{" + ",".join(f"{k}={_toml_str(v)}" for k, v in spec["env"].items()) + "}"
    args_toml = "[" + ",".join(_toml_str(a) for a in spec["args"]) + "]"
    return [
        "-c", f"{key}.command={_toml_str(spec['command'])}",
        "-c", f"{key}.args={args_toml}",
        "-c", f"{key}.env={env_toml}",
        "-c", f'{key}.default_tools_approval_mode="approve"',
        # Approval-gated calls wait inline for the user's click (~40 s).
        "-c", f"{key}.tool_timeout_sec=180",
    ]


def _claude_dev_mcp_args(task: ProjectTask) -> list[str]:
    config = {"mcpServers": {DEV_MCP_SERVER_NAME: {"type": "stdio", **_dev_mcp_server_spec(task)}}}
    return [
        "--mcp-config", json.dumps(config, separators=(",", ":")),
        "--allowedTools", f"mcp__{DEV_MCP_SERVER_NAME}",
    ]


def _cursor_mcp_state_dir() -> Path:
    d = Path(os.path.expanduser("~")) / ".decisions" / "cursor-mcp-backups"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


def _cursor_mcp_keys(target: Path) -> tuple[Path, Path, Path]:
    import hashlib as _hashlib

    key = _hashlib.sha256(str(target).encode()).hexdigest()[:24]
    d = _cursor_mcp_state_dir()
    return d / f"{key}.orig", d / f"{key}.created", d / f"{key}.lock"


def _cursor_mcp_recover(target: Path) -> None:
    """Undo a run that crashed before its finally block (backup outside the project)."""
    orig, created, _lock = _cursor_mcp_keys(target)
    if orig.exists():
        meta = json.loads(orig.read_text())
        target.write_bytes(bytes.fromhex(meta["data"]))
        os.chmod(target, meta["mode"])
        os.utime(target, ns=(meta["atime_ns"], meta["mtime_ns"]))
        orig.unlink()
    elif created.exists():
        target.unlink(missing_ok=True)
        if json.loads(created.read_text()).get("created_dir"):
            try:
                target.parent.rmdir()
            except OSError:
                pass
        created.unlink()


def _cursor_dev_mcp_install(task: ProjectTask) -> Optional[dict[str, Any]]:
    """cursor-agent has no per-run MCP flag (CURSOR_CONFIG_DIR / --add-dir are ignored for
    MCP), so for development turns we add our server to <project>/.cursor/mcp.json for the
    run only. An existing user file is merged and restored byte-for-byte afterwards; a
    backup outside the project allows recovery after a crash. Opt out with
    DECISIONS_CURSOR_DEV_MCP=off."""
    if os.environ.get(_CURSOR_DEV_MCP_ENV, "").strip().lower() in {"off", "0", "false"} or not _reg()._dev_tools_enabled(task):
        return None
    import fcntl as _fcntl

    target = Path(task.folder) / ".cursor" / "mcp.json"
    orig, created, lock_path = _cursor_mcp_keys(target)
    lock = open(lock_path, "w")
    try:
        _fcntl.flock(lock, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
    except OSError:
        lock.close()
        return None  # another Cursor dev run on this project holds it; never stack edits
    try:
        _cursor_mcp_recover(target)
        entry = _dev_mcp_server_spec(task)
        if target.exists():
            raw = target.read_bytes()
            try:
                data = json.loads(raw or b"{}")
            except ValueError:
                lock.close()
                return None  # unparseable user file: leave it alone
            if not isinstance(data, dict):
                lock.close()
                return None
            st = target.stat()
            orig.write_text(json.dumps({"data": raw.hex(), "mode": st.st_mode & 0o7777,
                                        "atime_ns": st.st_atime_ns, "mtime_ns": st.st_mtime_ns}))
            os.chmod(orig, 0o600)
            servers = data.get("mcpServers") if isinstance(data.get("mcpServers"), dict) else {}
            merged = {**data, "mcpServers": {**servers, DEV_MCP_SERVER_NAME: entry}}
            target.write_text(json.dumps(merged, indent=1))
            return {"path": target, "lock": lock, "restored_from": orig}
        created_dir = not target.parent.exists()
        created.write_text(json.dumps({"created_dir": created_dir}))
        target.parent.mkdir(exist_ok=True)
        target.write_text(json.dumps({"mcpServers": {DEV_MCP_SERVER_NAME: entry}}, indent=1))
        return {"path": target, "lock": lock, "restored_from": None}
    except Exception:
        try:
            _cursor_mcp_recover(target)
        finally:
            lock.close()
        return None


def _cursor_dev_mcp_remove(state: Optional[dict[str, Any]]) -> None:
    if not state:
        return
    try:
        _cursor_mcp_recover(Path(state["path"]))
    except Exception:
        pass
    finally:
        try:
            state["lock"].close()
        except Exception:
            pass




def __getattr__(name: str):
    return getattr(_reg(), name)
