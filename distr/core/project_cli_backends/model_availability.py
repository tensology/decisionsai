"""Track models that a catalog or runtime probe proved unavailable.

A 404 or model-not-found result marks the route unavailable until a later
probe succeeds. Routing reads this registry and skips dead models. Secrets
are never stored here.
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
    r"\bmodel[ _-]+not[ _-]+found\b|\bmodel_not_found\b",
    re.I,
)


def is_model_not_found_error(error: str | BaseException | None, *, status_code: Any = None) -> bool:
    """Return True when the error proves the selected model id does not exist."""
    if status_code in {404, "404"}:
        return True
    text = str(error or "").strip()
    if not text:
        return False
    return bool(_NOT_FOUND_RE.search(text))


def _norm(value: str | None) -> str:
    return str(value or "").strip().lower()


def _key(backend: str | None, provider: str | None, model: str | None) -> tuple[str, str, str]:
    return (_norm(backend), _norm(provider), str(model or "").strip())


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
        key = _key(row.get("backend"), row.get("provider"), model)
        _UNAVAILABLE[key] = {
            "backend": key[0],
            "provider": key[1],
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
    reason: str = "HTTP 404 model not found",
) -> None:
    """Record that this route returned 404 / model not found."""
    model_id = str(model or "").strip()
    if not model_id or model_id.lower() in {"auto", "default"}:
        return
    key = _key(backend, provider, model_id)
    with _LOCK:
        _load_locked()
        _UNAVAILABLE[key] = {
            "backend": key[0],
            "provider": key[1],
            "model": model_id,
            "reason": str(reason or "model not found")[:400],
        }
        # Also index by model id alone so routing can skip it across providers.
        _UNAVAILABLE[_key(backend, "", model_id)] = dict(_UNAVAILABLE[key])
        _save_locked()
    try:
        from distr.core.project_cli_backends.catalog_probe import _MODEL_RESULT_CACHE, _MODEL_RESULT_CACHE_LOCK

        with _MODEL_RESULT_CACHE_LOCK:
            _MODEL_RESULT_CACHE.clear()
    except Exception:
        pass
    logger.warning(
        "Model marked unavailable after probe: backend=%s provider=%s model=%s reason=%s",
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
) -> None:
    """Clear a previous unavailable mark after a successful probe."""
    model_id = str(model or "").strip()
    if not model_id:
        return
    with _LOCK:
        _load_locked()
        for key in list(_UNAVAILABLE):
            if key[2] == model_id and (not backend or key[0] in {"", _norm(backend)}):
                _UNAVAILABLE.pop(key, None)
        _save_locked()


def model_is_unavailable(
    model: str | None,
    *,
    backend: str | None = None,
    provider: str | None = None,
) -> bool:
    """True when a probe marked this model unavailable and no later probe cleared it."""
    model_id = str(model or "").strip()
    if not model_id or model_id.lower() in {"auto", "default"}:
        return False
    with _LOCK:
        _load_locked()
        if _key(backend, provider, model_id) in _UNAVAILABLE:
            return True
        if _key(backend, "", model_id) in _UNAVAILABLE:
            return True
        for key in _UNAVAILABLE:
            if key[2] == model_id:
                return True
    return False


def unavailable_models(*, backend: str | None = None) -> list[dict[str, str]]:
    """Return the current unavailable model records for health and logs."""
    wanted = _norm(backend)
    with _LOCK:
        _load_locked()
        rows = []
        seen: set[tuple[str, str, str]] = set()
        for key, row in _UNAVAILABLE.items():
            if wanted and key[0] not in {"", wanted}:
                continue
            ident = (row.get("backend") or "", row.get("provider") or "", row.get("model") or "")
            if ident in seen:
                continue
            seen.add(ident)
            rows.append(dict(row))
        return rows


def record_model_probe_result(
    *,
    backend: str | None,
    model: str | None,
    provider: str | None = None,
    status_code: Any = None,
    error: str = "",
    ok: bool = False,
) -> bool:
    """Update availability from one probe or runtime result.

    Returns True when the model is unavailable after this observation.
    """
    if ok:
        mark_model_available(backend, model, provider=provider)
        return False
    if is_model_not_found_error(error, status_code=status_code):
        mark_model_unavailable(
            backend,
            model,
            provider=provider,
            reason=str(error or f"HTTP {status_code or 404} model not found"),
        )
        return True
    return model_is_unavailable(model, backend=backend, provider=provider)
