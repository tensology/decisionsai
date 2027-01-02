"""Development harness module: local_workers."""
from __future__ import annotations

import json
import logging
import os
import subprocess
from typing import Any
import uuid

from distr.core.db.time import utc_now_naive

from ._runtime import dh as _dh

logger = logging.getLogger("distr.core.workflow.development_harness")



ACTIVE_EXECUTION_STATUSES = {"initializing", "queued", "running", "waiting"}
_FOLLOWUP_STARTUP_PROCESS = uuid.uuid4().hex
# When this Decisions process started (naive UTC), and native jobs first seen
# without a live turn. A finished turn unregisters a moment before its result
# is saved; failing it on first sight labelled finished runs "interrupted".
_PROCESS_STARTED_AT = utc_now_naive()
_NATIVE_STALE_SEEN: dict[str, float] = {}
_NATIVE_STALE_GRACE_SECONDS = 20.0
CLI_BACKENDS = {
    "pi",
    "cursor",
    "codex",
    "claude_code",
    "antigravity",
    "opencode",
    "cline",
    "warp",
    "hermes_agent",
}


def is_cli_harness_backend(backend: str | None) -> bool:
    """True when this Development tier must run through its CLI worker."""
    value = str(backend or "").strip().lower()
    if value in {"agy", "antigravity_cli"}:
        return True
    return value in CLI_BACKENDS


def development_transport_for_backend(backend: str | None, *, fable_messages_route: bool = False) -> str:
    """Return the Development transport that matches the tier backend.

    CLI tiers, including Antigravity/agy, always use ``cli_harness``. Native is
    reserved for non-CLI API routes. Pi Fable messages stay on the native path.
    """
    if fable_messages_route:
        return "native"
    if is_cli_harness_backend(backend):
        return "cli_harness"
    return "native"
# Local Ollama workers appear beside Pi/Cursor/Codex. The picker source of truth
# is the live installed catalog (ollama list /api/tags) — not a hard-coded list.
# Optional label hints + legacy alias ids only; models are never pulled here.
LOCAL_OLLAMA_WORKER_PREFIX = "local_ollama:"
LOCAL_OLLAMA_LABEL_HINTS = {
    "qwen3.8:27b": "Qwen 3.8 27B",
    "muse-glimmer:30b-mlx": "Glimmer",
}
# Older UI pinned these synthetic harness ids; map them to exact Ollama tags.
LEGACY_LOCAL_WORKER_ALIASES = {
    "qwen38_27b": "qwen3.8:27b",
    "glimmer": "muse-glimmer:30b-mlx",
}
# Kept for callers/tests that still import the old name; not the picker source of truth.
LOCAL_HARNESS_PRESETS = {
    alias: {
        "backend": "pi",
        "model": model,
        "provider": "ollama",
        "label": LOCAL_OLLAMA_LABEL_HINTS.get(model, model),
    }
    for alias, model in LEGACY_LOCAL_WORKER_ALIASES.items()
}


def local_ollama_worker_id(model: str) -> str:
    tag = str(model or "").strip()
    return f"{LOCAL_OLLAMA_WORKER_PREFIX}{tag}" if tag else ""


_LOCAL_MODEL_PROVIDERS = {"ollama", "lmstudio", "lm_studio", "llamacpp", "llama_cpp"}


def hosted_cli_model_or_auto(backend: str, provider: str, model: str) -> str:
    """Drop a local/Ollama model id that cannot run on a hosted CLI backend.

    Codex and Claude Code talk to OpenAI/Anthropic; a stale local pin such as
    ``qwen3.8:27b`` (Ollama ``name:tag``) with provider ``openai`` can never
    start (run 150). Fall back to the CLI's own ``auto`` model instead.
    """
    clean_model = str(model or "").strip()
    if str(backend or "").strip().lower() not in {"codex", "claude_code"}:
        return clean_model
    if str(provider or "").strip().lower() in _LOCAL_MODEL_PROVIDERS:
        return clean_model
    if ":" in clean_model and "/" not in clean_model:
        return "auto"
    return clean_model


def parse_local_ollama_worker(backend: str | None) -> str | None:
    """Return the Ollama model tag for a local-worker harness id, else None."""
    raw = str(backend or "").strip()
    if not raw:
        return None
    lower = raw.lower()
    if lower.startswith(LOCAL_OLLAMA_WORKER_PREFIX):
        tag = raw[len(LOCAL_OLLAMA_WORKER_PREFIX) :].strip()
        return tag or None
    legacy = LEGACY_LOCAL_WORKER_ALIASES.get(lower)
    if legacy:
        return legacy
    preset = LOCAL_HARNESS_PRESETS.get(lower)
    if preset:
        return str(preset.get("model") or "").strip() or None
    return None


def local_ollama_worker_label(model: str) -> str:
    tag = str(model or "").strip()
    if not tag:
        return "Ollama"
    return LOCAL_OLLAMA_LABEL_HINTS.get(tag, tag)


def _is_excluded_local_worker_model(model: str) -> bool:
    lower = str(model or "").strip().lower()
    if not lower:
        return True
    if any(token in lower for token in ("embed", "embedding", "nomic-embed")):
        return True
    # Cloud tags stay selectable via Pi + provider; local workers are on-box only.
    # Covers ":cloud", "80b-cloud", "24b-cloud", etc.
    tag = lower.rsplit(":", 1)[-1]
    if "cloud" in tag:
        return True
    return False


def _ollama_reachable_installed_ids() -> set[str] | None:
    """Return installed Ollama model ids when the daemon is reachable.

    Returns None when Ollama cannot be listed (not installed / not running),
    so callers can fail closed instead of treating absence as an empty catalog.
    """
    ids: set[str] = set()
    listed = False
    try:
        from distr.gui.utils.get_ollama_models import get_installed_ollama_models

        for entry in get_installed_ollama_models() or []:
            mid = str(entry.get("id") or "").strip()
            if mid:
                ids.add(mid)
                listed = True
    except Exception:
        logger.debug("get_installed_ollama_models failed for local harness probe", exc_info=True)
    try:
        result = subprocess.run(
            ["ollama", "list"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0:
            listed = True
            for line in result.stdout.strip().splitlines()[1:]:
                parts = line.split()
                if parts:
                    ids.add(parts[0])
    except Exception:
        logger.debug("ollama list failed for local harness probe", exc_info=True)
    if not listed:
        try:
            import urllib.request

            host = (os.environ.get("OLLAMA_HOST") or "http://127.0.0.1:11434").rstrip("/")
            if not host.startswith(("http://", "https://")):
                host = "http://" + host
            req = urllib.request.Request(host + "/api/tags", method="GET")
            with urllib.request.urlopen(req, timeout=3) as response:
                payload = json.loads(response.read().decode("utf-8") or "{}")
            listed = True
            for entry in payload.get("models") or []:
                mid = str(entry.get("name") or entry.get("model") or "").strip()
                if mid:
                    ids.add(mid)
        except Exception:
            logger.debug("ollama /api/tags failed for local harness probe", exc_info=True)
    if not listed:
        return None
    return ids


def local_harness_model_is_available(
    model: str,
    *,
    installed: set[str] | None = None,
) -> bool:
    """True when the exact Ollama tag is installed and Ollama is reachable."""
    tag = str(model or "").strip()
    if not tag or _is_excluded_local_worker_model(tag):
        return False
    ids = installed if installed is not None else _dh()._ollama_reachable_installed_ids()
    if ids is None:
        return False
    return tag in ids


def local_harness_preset_is_available(
    preset_id: str,
    *,
    installed: set[str] | None = None,
) -> bool:
    """Compatibility wrapper: legacy alias or local_ollama:<tag> worker ids."""
    tag = parse_local_ollama_worker(preset_id)
    if not tag:
        return False
    return _dh().local_harness_model_is_available(tag, installed=installed)


def available_local_harness_workers() -> list[dict[str, Any]]:
    """Dynamic local workers for the picker = installed on-box Ollama chat models."""
    installed = _dh()._ollama_reachable_installed_ids()
    if installed is None:
        return []
    rows: list[dict[str, Any]] = []
    for tag in sorted(installed, key=lambda m: (local_ollama_worker_label(m).lower(), m.lower())):
        if _is_excluded_local_worker_model(tag):
            continue
        rows.append(
            {
                "id": local_ollama_worker_id(tag),
                "backend": "pi",
                "model": tag,
                "provider": "ollama",
                "label": local_ollama_worker_label(tag),
                "installed": True,
                "reachable": True,
            }
        )
    return rows


def available_local_harness_presets() -> list[dict[str, Any]]:
    """Alias for available_local_harness_workers (legacy name)."""
    return _dh().available_local_harness_workers()


def resolve_local_harness_selection(backend: str | None, model_name: str | None = None) -> dict[str, Any] | None:
    """Resolve a manual local-worker selection into Pi + Ollama route fields."""
    tag = parse_local_ollama_worker(backend)
    if not tag:
        # Also accept explicit pi+ollama pin that originated from a local worker.
        return None
    return {
        "worker_id": local_ollama_worker_id(tag),
        "backend": "pi",
        "model": tag,
        "provider": "ollama",
        "label": local_ollama_worker_label(tag),
        "local_harness_preset": local_ollama_worker_id(tag),
    }


def _unload_ollama_model(model: str) -> None:
    """Best-effort unload after a local harness preset finishes (no pulls)."""
    model_id = str(model or "").strip()
    if not model_id:
        return
    try:
        import json
        import urllib.request

        host = (os.environ.get("OLLAMA_HOST") or "http://127.0.0.1:11434").rstrip("/")
        if not host.startswith(("http://", "https://")):
            host = "http://" + host
        payload = json.dumps({"model": model_id, "keep_alive": 0}).encode("utf-8")
        req = urllib.request.Request(
            host + "/api/generate",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=8) as response:
            response.read()
        logger.info("Unloaded local harness model %s (keep_alive=0)", model_id)
    except Exception:
        logger.debug("Could not unload local harness model %s", model_id, exc_info=True)



