"""Shared model/catalog probing for workflow CLI backends."""

from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from distr.core.project_cli_backends import get_backend, normalize_backend_id
from distr.core.project_cli_backends.ide_handoff import is_ide_backend
from distr.core.project_cli_backends.models_catalog import (
    dedupe_model_entries,
    model_catalog_summary,
    model_entry,
    opencode_models,
    pi_cli_models,
    recommend_cli_model,
)
from distr.core.project_cli_backends.registry import _cursor_api_key


CLI_BACKEND_IDS = (
    "codex",
    "claude_code",
    "opencode",
    "cursor",
    "cline",
    "pi",
    "antigravity",
    "warp",
    "hermes_agent",
)
VERIFIED_MODEL_SOURCES = {
    "anthropic-api",
    "codex-app-server",
    "cursor-api",
    "antigravity-cli",
    "cursor-cli",
    "opencode-cli",
    "pi-models",
}
PARTIAL_MODEL_SOURCES = {
    "antigravity-defaults",
    "claude-code-aliases",
    "cline-config",
    "codex-unverified",
    "cursor-defaults",
}

_MODEL_RESULT_CACHE_LOCK = threading.RLock()
_MODEL_RESULT_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any]]] = {}
_MODEL_RESULT_CACHE_TTL_SECONDS = 120.0


def _settings_fingerprint(settings: dict | None) -> str:
    settings = settings or {}
    keys = (
        "anthropic_key",
        "cursor_key",
        "gemini_enabled",
        "gemini_key",
        "groq_enabled",
        "groq_key",
        "kilo_enabled",
        "kilo_key",
        "nvidia_enabled",
        "nvidia_key",
        "ollama_enabled",
        "ollama_url",
        "openai_key",
        "openrouter_enabled",
        "openrouter_key",
    )
    payload = {key: settings.get(key) for key in keys}
    return json.dumps(payload, sort_keys=True, default=str)


def _clone_model_result(result: dict[str, Any]) -> dict[str, Any]:
    cloned = dict(result or {})
    cloned["models"] = [dict(model) for model in cloned.get("models") or []]
    return cloned


def cursor_cli_models() -> tuple[list[dict], str, str]:
    """Prefer account-login catalog from cursor-agent; no API key required."""
    fallback = [
        model_entry("auto", "cursor", "Auto", scope="scoped"),
        model_entry("composer-2.5", "cursor", scope="scoped"),
        model_entry("composer-2.5-fast", "cursor", scope="scoped", tier="low"),
        model_entry("cursor-grok-4.6-medium", "cursor", "Cursor Grok 4.6 Medium", scope="scoped", free=False),
        model_entry("grok-4.5", "cursor", "Grok 4.5", scope="available", free=False),
        model_entry("gpt-5.3-codex", "cursor", scope="available", free=False),
        model_entry("gpt-5.5-medium", "cursor", scope="available", free=False),
    ]
    path = None
    try:
        from distr.core.project_cli_backends.registry import _first_executable

        path = _first_executable(["cursor-agent", "agent"])
    except Exception:
        path = None
    if not path:
        return fallback, "cursor-defaults", "cursor-agent not found; showing Cursor defaults."
    try:
        result = subprocess.run(
            [path, "--list-models"],
            capture_output=True,
            text=True,
            timeout=20,
            env={k: v for k, v in os.environ.items() if k not in {"CURSOR_API_KEY", "CURSOR_AUTH_TOKEN"}},
        )
    except Exception as exc:
        return fallback, "cursor-defaults", f"Could not list Cursor CLI models: {exc}."
    text = f"{result.stdout or ''}\n{result.stderr or ''}".strip()
    low = text.lower()
    if "authentication required" in low or "not logged in" in low:
        return fallback, "cursor-defaults", "Cursor CLI not logged in. Run: cursor-agent login"
    models: list[dict] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.lower().startswith("tip:") or "available model" in line.lower():
            continue
        # Formats: "id - Name" or bare id
        if " - " in line:
            mid, name = line.split(" - ", 1)
            mid, name = mid.strip(), name.strip()
        else:
            mid, name = line, line
        if mid:
            models.append(model_entry(mid, "cursor", name or mid, scope="scoped", free=False))
    if not models:
        return fallback, "cursor-defaults", "Cursor CLI returned no models; showing defaults."
    return dedupe_model_entries([fallback[0]] + models), "cursor-cli", ""


def cursor_api_models(settings: dict) -> tuple[list[dict], str, str]:
    # Account CLI catalog first (subscription models). API key path is intentionally secondary.
    cli_models, cli_source, cli_message = cursor_cli_models()
    if cli_source == "cursor-cli":
        return cli_models, cli_source, cli_message
    fallback = [
        model_entry("auto", "cursor", "Auto", scope="scoped"),
        model_entry("composer-2.5", "cursor", scope="scoped"),
        model_entry("composer-2.5-fast", "cursor", scope="scoped", tier="low"),
        model_entry("cursor-grok-4.6-medium", "cursor", "Cursor Grok 4.6 Medium", scope="scoped", free=False),
        model_entry("grok-4.5", "cursor", "Grok 4.5", scope="available", free=False),
        model_entry("gpt-5.3-codex", "cursor", scope="available", free=False),
        model_entry("gpt-5.5-medium", "cursor", scope="available", free=False),
    ]
    api_key = _cursor_api_key()
    if not api_key:
        return cli_models, cli_source, cli_message or "No Cursor API key; use cursor-agent login for subscription models."
    req = urllib.request.Request(
        "https://api.cursor.com/v0/models",
        headers={
            "Authorization": f"Bearer {api_key}",
            "accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return fallback, "cursor-defaults", f"Cursor models API returned HTTP {exc.code}; showing defaults."
    except Exception as exc:
        return fallback, "cursor-defaults", f"Could not fetch Cursor models API: {exc}; showing defaults."
    raw_models = payload.get("models") or payload.get("data") or []
    models = []
    for raw in raw_models:
        if isinstance(raw, str):
            mid = raw
            name = raw
            scoped = True
        elif isinstance(raw, dict):
            mid = raw.get("id") or raw.get("name") or raw.get("model") or ""
            name = raw.get("display_name") or raw.get("name") or mid
            scoped = bool(raw.get("scoped") or raw.get("enabled") or raw.get("selected"))
        else:
            continue
        if mid:
            models.append(model_entry(mid, "cursor", name, scope="scoped" if scoped else "available", free=False))
    if not models:
        return fallback, "cursor-defaults", "Cursor models API returned no models; showing defaults."
    return dedupe_model_entries([fallback[0]] + models), "cursor-api", ""


def anthropic_models(settings: dict) -> tuple[list[dict], str, str]:
    api_key = (os.environ.get("ANTHROPIC_API_KEY") or settings.get("anthropic_key") or "").strip()
    aliases = [
        model_entry("default", "claude_code", "Default", scope="scoped"),
        model_entry("sonnet", "claude_code", "Sonnet", scope="scoped"),
        model_entry("opus", "claude_code", "Opus", scope="scoped", tier="high"),
        model_entry("haiku", "claude_code", "Haiku", scope="scoped", tier="low"),
        model_entry("sonnet[1m]", "claude_code", "Sonnet 1M", scope="scoped", tier="high"),
        model_entry("opusplan", "claude_code", "Opus plan", scope="scoped", tier="high"),
    ]
    if not api_key:
        return aliases, "claude-code-aliases", "No Anthropic API key configured; showing Claude Code aliases only."
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/models",
        headers={
            "x-api-key": api_key,
            "anthropic-version": "2026-10-21",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return aliases, "claude-code-aliases", f"Anthropic models API returned HTTP {exc.code}; showing aliases."
    except Exception as exc:
        return aliases, "claude-code-aliases", f"Could not fetch Anthropic models: {exc}; showing aliases."
    models = [
        model_entry(item.get("id") or "", "anthropic", item.get("display_name"), free=False, scope="available")
        for item in payload.get("data") or []
        if item.get("id")
    ]
    return dedupe_model_entries(aliases + models), "anthropic-api", ""


CODEX_NOT_FOUND_MESSAGE = "Codex CLI not found. Install it with: npm i -g @openai/codex"


def resolve_codex_binary() -> str | None:
    """Find the codex CLI even when the server's PATH lacks Homebrew/npm global bins."""
    import os
    import shutil

    found = shutil.which("codex")
    if found:
        return found
    for folder in ("/opt/homebrew/bin", "/usr/local/bin", os.path.expanduser("~/.npm-global/bin")):
        candidate = os.path.join(folder, "codex")
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def codex_models(settings: dict | None = None) -> tuple[list[dict], str, str]:
    del settings
    message = "Could not load the Codex session model catalog."
    process = None
    try:
        codex_binary = resolve_codex_binary()
        if not codex_binary:
            raise FileNotFoundError(CODEX_NOT_FOUND_MESSAGE)
        process = subprocess.Popen(
            [codex_binary, "app-server", "--listen", "stdio://"],
            # The npm codex shim needs node next to it; keep its folder on PATH for the child.
            env={**os.environ, "PATH": os.pathsep.join([os.path.dirname(codex_binary), os.environ.get("PATH", "")])},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            bufsize=1,
        )
        if process.stdin is None or process.stdout is None:
            raise RuntimeError("Codex app-server pipes are unavailable")
        responses: queue.Queue[dict | None] = queue.Queue()

        def read_responses() -> None:
            for line in process.stdout:
                try:
                    responses.put(json.loads(line))
                except (TypeError, ValueError):
                    continue
            responses.put(None)

        threading.Thread(target=read_responses, daemon=True).start()

        def request(request_id: int, method: str, params: dict) -> dict:
            process.stdin.write(json.dumps({"id": request_id, "method": method, "params": params}) + "\n")
            process.stdin.flush()
            deadline = time.monotonic() + 12
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"Codex app-server {method} timed out")
                try:
                    payload = responses.get(timeout=remaining)
                except queue.Empty as exc:
                    raise TimeoutError(f"Codex app-server {method} timed out") from exc
                if payload is None:
                    raise RuntimeError("Codex app-server exited before responding")
                if not isinstance(payload, dict):
                    continue
                if payload.get("id") == request_id:
                    if payload.get("error"):
                        raise RuntimeError(str(payload["error"]))
                    return payload.get("result") or {}

        request(
            1,
            "initialize",
            {"clientInfo": {"name": "DecisionsAI", "version": "1"}, "capabilities": {}},
        )
        catalog = request(2, "model/list", {"limit": 100, "includeHidden": False})
        models = []
        for item in catalog.get("data") or []:
            model_id = str(item.get("id") or item.get("model") or "").strip()
            if not model_id or item.get("hidden"):
                continue
            row = model_entry(
                model_id,
                "codex",
                str(item.get("displayName") or item.get("model") or model_id),
                free=False,
                scope="scoped",
            )
            row["supported_reasoning_efforts"] = [
                str(value.get("reasoningEffort") or "")
                for value in (item.get("supportedReasoningEfforts") or [])
                if value.get("reasoningEffort")
            ]
            row["default_reasoning_effort"] = str(item.get("defaultReasoningEffort") or "")
            row["input_modalities"] = list(item.get("inputModalities") or [])
            row["is_default"] = bool(item.get("isDefault"))
            models.append(row)
        if models:
            return dedupe_model_entries(models), "codex-app-server", ""
    except Exception as exc:
        message = CODEX_NOT_FOUND_MESSAGE if isinstance(exc, FileNotFoundError) else f"Could not load the Codex session model catalog: {exc}"
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()

    return (
        [model_entry("auto", "codex", "Auto", scope="scoped")],
        "codex-unverified",
        message,
    )


def cli_model_metadata(models: list[dict], *, complexity: str = "medium") -> dict:
    return {
        "summary": model_catalog_summary(models),
        "recommended_model": recommend_cli_model(models, complexity=complexity),
    }


def backend_truth_contract(status: Any, model_result: dict[str, Any] | None = None) -> dict[str, Any]:
    model_result = model_result or {}
    source = str(model_result.get("source") or "").strip()
    kind = str(model_result.get("kind") or "cli").strip()
    supports_model_picker = bool(model_result.get("supports_model_picker", True))
    models = model_result.get("models") or []
    verified_model_count = len([m for m in models if (m.get("id") or "").strip().lower() not in {"", "auto", "default"}])
    catalog_verified = source in VERIFIED_MODEL_SOURCES
    model_catalog_state = "verified" if catalog_verified else ("partial" if source in PARTIAL_MODEL_SOURCES or model_result.get("message") else "unknown")
    auth_verified = bool(getattr(status, "ready", False)) and str(getattr(status, "state", "") or "") != "auth_required"

    if not getattr(status, "installed", False):
        health_state = "missing"
        workflow_ready = False
        health_message = str(getattr(status, "message", "") or "Backend is not installed.")
    elif not getattr(status, "ready", False) or str(getattr(status, "state", "") or "") == "auth_required":
        health_state = "setup"
        workflow_ready = False
        health_message = str(getattr(status, "message", "") or getattr(status, "setup_instructions", "") or "Backend setup is incomplete.")
    elif kind != "cli" or not supports_model_picker:
        health_state = "ready"
        workflow_ready = True
        health_message = str(getattr(status, "message", "") or "Backend is ready.")
    elif catalog_verified:
        health_state = "ready"
        workflow_ready = True
        health_message = str(getattr(status, "message", "") or "Backend is ready and model catalog is verified.")
    else:
        health_state = "setup"
        workflow_ready = False
        health_message = str(model_result.get("message") or getattr(status, "message", "") or "Backend model catalog is not verified yet.")

    return {
        "workflow_ready": workflow_ready,
        "health_state": health_state,
        "health_message": health_message,
        "catalog_verified": catalog_verified,
        "model_catalog_state": model_catalog_state,
        "auth_verified": auth_verified,
        "verified_model_count": verified_model_count,
        "models_source": source,
    }


ANTIGRAVITY_FALLBACK_MODELS = (
    ("gemini-4-neon-high", "Gemini Neon (High)"),
    ("gemini-4-neon-xhigh", "Gemini Neon (XHigh)"),
    ("gemini-4-neon-medium", "Gemini Neon (Medium)"),
    ("gemini-4-neon-low", "Gemini Neon (Low)"),
    ("gemini-4-carbon-medium", "Gemini Carbon (Medium)"),
    ("gemini-4-carbon-high", "Gemini Carbon (High)"),
    ("gemini-4-carbon-low", "Gemini Carbon (Low)"),
    ("gemini-helium-high", "Gemini Helium (High)"),
    ("gemini-helium-xhigh", "Gemini Helium (XHigh)"),
    ("gemini-helium-medium", "Gemini Helium (Medium)"),
    ("gemini-helium-low", "Gemini Helium (Low)"),
    ("gemini-4-hydrogen-high", "Gemini Hydrogen (High)"),
    ("gemini-4-hydrogen-xhigh", "Gemini Hydrogen (XHigh)"),
    ("gemini-4-hydrogen-medium", "Gemini Hydrogen (Medium)"),
    ("gemini-4-hydrogen-low", "Gemini Hydrogen (Low)"),
    ("gemini-pro-orchestrator-neon", "Orchestrator (Neon)"),
    ("gemini-pro-orchestrator", "Orchestrator (Carbon)"),
    ("claude-opus-5-6-low", "Claude Opus 5.6 (Low)"),
    ("claude-opus-5-6-medium", "Claude Opus 5.6 (Medium)"),
    ("claude-opus-5-6-high", "Claude Opus 5.6 (High)"),
    ("claude-sonnet-5-6-low", "Claude Sonnet 5.6 (Low)"),
    ("claude-sonnet-5-6-medium", "Claude Sonnet 5.6 (Medium)"),
    ("claude-sonnet-5-6-high", "Claude Sonnet 5.6 (High)"),
    ("claude-opus-5-5-low", "Claude Opus 5.5 (Low)"),
    ("claude-opus-5-5-medium", "Claude Opus 5.5 (Medium)"),
    ("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
    ("claude-sonnet-5-5-low", "Claude Sonnet 5.5 (Low)"),
    ("claude-sonnet-5-5-medium", "Claude Sonnet 5.5 (Medium)"),
    ("claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High)"),
)


def _antigravity_model_entry(model_id: str, name: str) -> dict:
    low = model_id.lower()
    provider = "google" if low.startswith("gemini") else ("anthropic" if low.startswith("claude") else "antigravity")
    suffix = low.rsplit("-", 1)[-1]
    tier = "high" if suffix in {"high", "xhigh"} else ("low" if suffix == "low" else "standard")
    return model_entry(model_id, provider, name or model_id, free=False, tier=tier, scope="scoped")


def antigravity_cli_models() -> tuple[list[dict], str, str]:
    """Read the current model catalog from the signed-in Antigravity CLI."""
    auto = {"id": "auto", "name": "Auto", "provider": "antigravity", "backend_id": "antigravity"}
    fallback = [dict(auto)] + [_antigravity_model_entry(mid, name) for mid, name in ANTIGRAVITY_FALLBACK_MODELS]
    from distr.core.antigravity_cli_setup import find_antigravity_cli

    path = find_antigravity_cli()
    if not path:
        return fallback, "antigravity-defaults", "Antigravity CLI (agy) not found; showing Antigravity defaults."
    try:
        result = subprocess.run(
            [path, "models"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=25,
            stdin=subprocess.DEVNULL,
        )
    except Exception as exc:
        return fallback, "antigravity-defaults", f"Could not list Antigravity models: {exc}."
    if result.returncode != 0:
        return fallback, "antigravity-defaults", "Could not list Antigravity models; showing defaults. Check agy login."

    models: list[dict] = []
    for raw in (result.stdout or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if "\t" in line:
            mid, name = line.split("\t", 1)
        elif not any(ch.isspace() for ch in line) and "-" in line:
            mid, name = line, ""
        else:
            continue
        mid, name = mid.strip(), name.strip()
        if mid == "auto" or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:/-]*", mid):
            continue
        models.append(_antigravity_model_entry(mid, name))
    if not models:
        return fallback, "antigravity-defaults", "Antigravity CLI returned no models; showing defaults."
    return dedupe_model_entries([dict(auto)] + models), "antigravity-cli", ""


def models_for_cli_backend(backend_id: str, settings: dict | None = None) -> dict[str, Any]:
    backend_id = normalize_backend_id(backend_id)
    settings = settings or {}
    cache_key = (backend_id, _settings_fingerprint(settings))
    now = time.time()
    with _MODEL_RESULT_CACHE_LOCK:
        cached = _MODEL_RESULT_CACHE.get(cache_key)
        if cached and now - cached[0] < _MODEL_RESULT_CACHE_TTL_SECONDS:
            return _clone_model_result(cached[1])
    if is_ide_backend(backend_id):
        return {
            "models": [],
            "source": "ide",
            "message": "IDE backends choose the model inside the editor.",
            "kind": "ide",
            "supports_model_picker": False,
        }
    if backend_id == "cursor":
        models, source, message = cursor_api_models(settings)
    elif backend_id == "claude_code":
        models, source, message = anthropic_models(settings)
    elif backend_id == "codex":
        models, source, message = codex_models(settings)
    elif backend_id == "cline":
        models, source, message = (
            [{"id": "auto", "name": "Auto", "provider": "cline", "backend_id": backend_id}],
            "cline-config",
            "Default model comes from cline auth; override per task with -m.",
        )
    elif backend_id == "opencode":
        models, source, message = opencode_models(settings)
    elif backend_id == "antigravity":
        models, source, message = antigravity_cli_models()
    elif backend_id == "warp":
        models, source, message = (
            [{"id": "auto", "name": "Auto", "provider": "warp", "backend_id": backend_id}],
            "warp-config",
            "Default model comes from Warp Oz; override per task with --model.",
        )
    elif backend_id == "hermes_agent":
        models, source, message = (
            [{"id": "auto", "name": "Auto", "provider": "hermes_agent", "backend_id": backend_id}],
            "hermes-config",
            "Default model comes from hermes setup; override per task with --model.",
        )
    else:
        models, source, message = pi_cli_models(settings), "pi-models", ""
    from distr.core.project_cli_backends.model_availability import model_is_unavailable

    kept = []
    dropped = []
    for model in models:
        model["backend_id"] = backend_id
        model_id = str(model.get("id") or "").strip()
        provider = str(model.get("provider") or "").strip()
        if model_id and model_is_unavailable(
            model_id, backend=backend_id, provider=provider, transport="cli_harness"
        ):
            model["available"] = False
            dropped.append(model_id)
            continue
        model["available"] = True
        kept.append(model)
    if dropped:
        extra = "Unavailable after 404/model-not-found probe: " + ", ".join(dropped) + "."
        message = f"{message} {extra}".strip() if message else extra
        models = kept
    else:
        models = kept
    result = {
        "models": models,
        "source": source,
        "message": message,
        "kind": "cli",
        "supports_model_picker": True,
        "unavailable_models": dropped,
    }
    with _MODEL_RESULT_CACHE_LOCK:
        _MODEL_RESULT_CACHE[cache_key] = (now, _clone_model_result(result))
    return result


def codex_automatic_model_override(project_folder: str) -> str:
    """Replace a stale CLI default only when the signed-in catalog proves it unavailable."""
    config_dir = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        if project_folder:
            folder = Path(project_folder).resolve()
            if any((path / ".codex" / "config.toml").is_file() for path in (folder, *folder.parents)
                   if path / ".codex" != config_dir):
                return ""
        with (config_dir / "config.toml").open("rb") as config_file:
            config = tomllib.load(config_file)
    except (OSError, ValueError):
        return ""
    configured = config.get("model")
    if (not isinstance(configured, str) or not configured or config.get("profile")
            or config.get("model_provider") not in (None, "openai")):
        return ""

    catalog = models_for_cli_backend("codex")
    if catalog["source"] != "codex-app-server":
        return ""
    models = catalog["models"]
    if any(model["id"] == configured for model in models):
        return ""
    return next((model["id"] for model in models if model.get("is_default")), "")


def backend_capability_contract(backend_id: str) -> list[dict[str, Any]]:
    backend_id = normalize_backend_id(backend_id)
    if backend_id == "codex":
        return [
            {"id": "model", "label": "Model", "source": "verified-if-codex-reports", "values": []},
            {"id": "reasoning_effort", "label": "Reasoning effort", "source": "app-integration", "values": ["low", "medium", "high"]},
            {"id": "service_tier", "label": "Service tier", "source": "app-integration", "values": ["default", "flex", "fast"]},
        ]
    if backend_id == "claude_code":
        return [
            {"id": "model", "label": "Model alias", "source": "verified-alias-or-api", "values": ["default", "sonnet", "opus", "haiku", "sonnet[1m]", "opusplan"]},
        ]
    if backend_id in {"cursor", "opencode", "cline", "pi", "antigravity", "warp", "hermes_agent"}:
        return [
            {"id": "model", "label": "Model", "source": "verified-when-cli-or-provider-reports", "values": []},
        ]
    return []


def backend_probe_commands(backend_id: str, executable_path: str | None) -> list[list[str]]:
    backend_id = normalize_backend_id(backend_id)
    executable = executable_path or backend_id
    if backend_id == "codex":
        return [[executable, "doctor", "--json"], [executable, "exec", "--help"], [executable, "--help"]]
    if backend_id == "cursor":
        return [[executable, "--version"], [executable, "status"]]
    if backend_id == "claude_code":
        return [[executable, "--version"], [executable, "--help"]]
    if backend_id == "opencode":
        return [[executable, "models"], [executable, "--help"]]
    if backend_id == "cline":
        return [[executable, "--version"], [executable, "--help"]]
    if backend_id == "pi":
        return [[executable, "--version"]]
    if backend_id == "antigravity":
        return [[executable, "--version"], [executable, "--help"]]
    if backend_id == "warp":
        return [[executable, "--version"], [executable, "agent", "--help"]]
    if backend_id == "hermes_agent":
        return [[executable, "--version"], [executable, "chat", "--help"]]
    return [[executable, "--help"]]


def run_probe_command(argv: list[str]) -> dict[str, Any]:
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=12,
        )
        stdout = (result.stdout or "").strip()
        stderr = (result.stderr or "").strip()
        return {
            "argv": argv,
            "ok": result.returncode == 0,
            "returncode": result.returncode,
            "stdout": stdout[:4000],
            "stderr": stderr[:4000],
        }
    except FileNotFoundError as exc:
        return {"argv": argv, "ok": False, "returncode": None, "stdout": "", "stderr": str(exc)}
    except Exception as exc:
        return {"argv": argv, "ok": False, "returncode": None, "stdout": "", "stderr": str(exc)}


def probe_cli_backend(backend_id: str, settings: dict | None = None) -> dict[str, Any]:
    backend_id = normalize_backend_id(backend_id)
    backend = get_backend(backend_id)
    status = backend.setup_status()
    model_result = models_for_cli_backend(backend_id, settings)
    commands = [run_probe_command(argv) for argv in backend_probe_commands(backend_id, status.path)]
    next_step = ""
    if not status.ready:
        next_step = status.message or status.setup_instructions or ""
    elif model_result.get("message"):
        next_step = str(model_result.get("message") or "")
    truth = backend_truth_contract(status, model_result)
    from distr.core.project_cli_backends.model_availability import unavailable_models

    dead = unavailable_models(backend=backend_id)
    if dead:
        names = ", ".join(sorted({str(row.get("model") or "") for row in dead if row.get("model")}))
        dead_note = f"Unavailable model(s) after 404/model-not-found probe: {names}."
        truth = dict(truth)
        truth["unavailable_models"] = dead
        truth["health_message"] = (
            f"{truth.get('health_message') or ''} {dead_note}".strip()
        )
        if not next_step:
            next_step = dead_note
        import logging

        logging.getLogger(__name__).warning("Catalog probe for %s: %s", backend_id, dead_note)
    return {
        "backend_id": backend_id,
        "backend_name": backend.name,
        "status": status.to_dict(),
        "model_result": model_result,
        "model_metadata": cli_model_metadata(model_result.get("models") or []),
        "truth": truth,
        "capabilities": backend_capability_contract(backend_id),
        "probe_commands": commands,
        "next_step": next_step,
        "unavailable_models": dead,
    }
