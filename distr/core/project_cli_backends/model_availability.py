"""Track models that a catalog or runtime probe proved unavailable.

Availability is keyed on ``(backend, transport, model)``. A Gemini API 404
for an Antigravity CLI model id must not blacklist the same id on the agy
CLI transport. Secrets are never stored here.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_LOCK = threading.RLock()
_UNAVAILABLE: dict[tuple[str, str, str], dict[str, str]] = {}
_LOADED = False

_NOT_FOUND_RE = re.compile(
    r"\b(?:HTTP|status|Error code:)\s*404\b|\b404\b.*\b(?:model|not found)\b|"
    r"\bmodel[ _-]+not[ _-]+found\b|\bmodel_not_found\b|\bis not found for API version\b",
    re.I,
)


def is_model_not_found_error(error: str | BaseException | None, *, status_code: Any = None) -> bool:
    """Return True when the error proves the selected model id does not exist on that transport."""
    if status_code in {404, "404"}:
        return True
    text = str(error or "").strip()
    if not text:
        return False
    return bool(_NOT_FOUND_RE.search(text))


def _norm(value: str | None) -> str:
    return str(value or "").strip().lower()


def infer_transport(backend: str | None, transport: str | None = None) -> str:
    """Return the transport name used as part of the availability key."""
    explicit = _norm(transport)
    if explicit:
        return explicit
    try:
        from distr.core.workflow.development_harness.local_workers import is_cli_harness_backend

        if is_cli_harness_backend(backend):
            return "cli_harness"
    except Exception:
        pass
    return "native"


def _key(backend: str | None, transport: str | None, model: str | None) -> tuple[str, str, str]:
    return (_norm(backend), infer_transport(backend, transport), str(model or "").strip())


def _store_path() -> Path:
    override = os.environ.get("DECISIONS_MODEL_AVAILABILITY_FILE", "").strip()
    if override:
        return Path(override).expanduser()
    root = Path(os.environ.get("DECISIONS_HOME") or Path.home() / ".decisions")
    return root / "model_availability.json"


def _load_locked() -> None:
    global _LOADED
    if _LOADED:
        return
    _LOADED = True
    path = _store_path()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return
    rows = payload.get("unavailable") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return
    for row in rows:
        if not isinstance(row, dict):
            continue
        model = str(row.get("model") or "").strip()
        if not model:
            continue
        transport = str(row.get("transport") or "").strip()
        # Legacy rows without a transport came from the old global blacklist.
        # Keep them only as unmatched history so they cannot hide a CLI model
        # that a different transport 404'd.
        if not transport:
            continue
        key = _key(row.get("backend"), transport, model)
        _UNAVAILABLE[key] = {
            "backend": key[0],
            "transport": key[1],
            "provider": _norm(row.get("provider")),
            "model": model,
            "reason": str(row.get("reason") or "model not found")[:400],
        }


def _save_locked() -> None:
    path = _store_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"unavailable": list(_UNAVAILABLE.values())}
        path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    except OSError:
        logger.debug("Could not persist model availability registry", exc_info=True)


def reset_model_availability_for_tests() -> None:
    """Clear in-memory and on-disk probe state. Tests only."""
    global _LOADED
    with _LOCK:
        _UNAVAILABLE.clear()
        _LOADED = True
        path = _store_path()
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def mark_model_unavailable(
    backend: str | None,
    model: str | None,
    *,
    provider: str | None = None,
    transport: str | None = None,
    reason: str = "HTTP 404 model not found",
) -> None:
    """Record that this backend+transport+model route returned 404 / model not found."""
    model_id = str(model or "").strip()
    if not model_id or model_id.lower() in {"auto", "default"}:
        return
    key = _key(backend, transport, model_id)
    with _LOCK:
        _load_locked()
        _UNAVAILABLE[key] = {
            "backend": key[0],
            "transport": key[1],
            "provider": _norm(provider),
            "model": model_id,
            "reason": str(reason or "model not found")[:400],
        }
        _save_locked()
    try:
        from distr.core.project_cli_backends.catalog_probe import _MODEL_RESULT_CACHE, _MODEL_RESULT_CACHE_LOCK

        with _MODEL_RESULT_CACHE_LOCK:
            _MODEL_RESULT_CACHE.clear()
    except Exception:
        pass
    logger.warning(
        "Model marked unavailable after probe: backend=%s transport=%s model=%s reason=%s",
        key[0] or "-",
        key[1] or "-",
        model_id,
        str(reason or "model not found")[:200],
    )


def mark_model_available(
    backend: str | None,
    model: str | None,
    *,
    provider: str | None = None,
    transport: str | None = None,
) -> None:
    """Clear a previous unavailable mark after a successful probe on the same transport."""
    del provider
    model_id = str(model or "").strip()
    if not model_id:
        return
    key = _key(backend, transport, model_id)
    with _LOCK:
        _load_locked()
        _UNAVAILABLE.pop(key, None)
        _save_locked()


def model_is_unavailable(
    model: str | None,
    *,
    backend: str | None = None,
    provider: str | None = None,
    transport: str | None = None,
) -> bool:
    """True when this backend+transport+model was marked unavailable."""
    del provider
    model_id = str(model or "").strip()
    if not model_id or model_id.lower() in {"auto", "default"}:
        return False
    key = _key(backend, transport, model_id)
    with _LOCK:
        _load_locked()
        return key in _UNAVAILABLE


def unavailable_models(*, backend: str | None = None, transport: str | None = None) -> list[dict[str, str]]:
    """Return the current unavailable model records for health and logs."""
    wanted_backend = _norm(backend)
    wanted_transport = _norm(transport)
    with _LOCK:
        _load_locked()
        rows = []
        for key, row in _UNAVAILABLE.items():
            if wanted_backend and key[0] not in {"", wanted_backend}:
                continue
            if wanted_transport and key[1] != wanted_transport:
                continue
            rows.append(dict(row))
        return rows


def record_model_probe_result(
    *,
    backend: str | None,
    model: str | None,
    provider: str | None = None,
    transport: str | None = None,
    status_code: Any = None,
    error: str = "",
    ok: bool = False,
) -> bool:
    """Update availability from one probe or runtime result.

    Returns True when the model is unavailable on this transport after the observation.
    """
    if ok:
        mark_model_available(backend, model, provider=provider, transport=transport)
        return False
    if is_model_not_found_error(error, status_code=status_code):
        mark_model_unavailable(
            backend,
            model,
            provider=provider,
            transport=transport,
            reason=str(error or f"HTTP {status_code or 404} model not found"),
        )
        return True
    return model_is_unavailable(model, backend=backend, provider=provider, transport=transport)
