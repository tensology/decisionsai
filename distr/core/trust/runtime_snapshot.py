"""Canonical settings + policy snapshot shared by trust/routing/permissions code.

The underlying settings wrapper cache already avoids DB reads; this layer keeps
one immutable MappingProxy snapshot so hot callers do not deep-copy or re-merge
the settings dict repeatedly. Invalidation follows the settings revision and
the underlying DB-load counter.
"""
from __future__ import annotations

import os
import threading
from types import MappingProxyType
from typing import Any, Mapping

from .policy_packs import load_project_policy

_LOCK = threading.RLock()
_SETTINGS_CACHE: dict[str, Any] = {"key": None, "snapshot": None, "hits": 0, "builds": 0}
_POLICY_CACHE: dict[tuple, Mapping[str, Any]] = {}
_POLICY_STATS = {"hits": 0, "loads": 0}


def _settings_key() -> tuple | None:
    try:
        from distr.core import settings as settings_module

        revision_fn = getattr(settings_module, "get_settings_revision", None)
        stats_fn = getattr(settings_module, "get_settings_wrapper_cache_stats", None)
        revision = revision_fn() if callable(revision_fn) else None
        stats = stats_fn() if callable(stats_fn) else {}
        loads = stats.get("db_loads") if isinstance(stats, dict) else None
        if type(revision) is not int or type(loads) is not int:
            return None
        return (
            revision, loads, os.environ.get("DECISIONS_DB_DIR", ""),
            os.environ.get("DECISIONSAI_SETTINGS_SECRET", ""),
        )
    except Exception:
        return None


def settings_snapshot() -> Mapping[str, Any]:
    key = _settings_key()
    if key is not None:
        with _LOCK:
            if _SETTINGS_CACHE.get("key") == key and _SETTINGS_CACHE.get("snapshot") is not None:
                _SETTINGS_CACHE["hits"] += 1
                return _SETTINGS_CACHE["snapshot"]
    from distr.core.settings import load_settings_from_db

    values = load_settings_from_db()
    snapshot = MappingProxyType(dict(values) if isinstance(values, dict) else {})
    if key is not None:
        with _LOCK:
            _SETTINGS_CACHE["key"] = key
            _SETTINGS_CACHE["snapshot"] = snapshot
            _SETTINGS_CACHE["builds"] += 1
    return snapshot


def policy_snapshot(project_id: int | str | None) -> Mapping[str, Any]:
    if project_id in (None, ""):
        return MappingProxyType({})
    from .policy_packs import project_policy_path

    path = project_policy_path(project_id)
    try:
        stat = path.stat()
        key = (str(path), stat.st_mtime_ns, stat.st_size)
    except OSError:
        key = (str(path), 0, 0)
    with _LOCK:
        cached = _POLICY_CACHE.get(key)
        if cached is not None:
            _POLICY_STATS["hits"] += 1
            return cached
    policy = MappingProxyType(dict(load_project_policy(project_id)))
    with _LOCK:
        _POLICY_STATS["loads"] += 1
        _POLICY_CACHE[key] = policy
        if len(_POLICY_CACHE) > 128:
            for old in list(_POLICY_CACHE)[:64]:
                _POLICY_CACHE.pop(old, None)
    return policy


def snapshot_stats() -> dict[str, int]:
    with _LOCK:
        return {
            "settings_hits": int(_SETTINGS_CACHE.get("hits") or 0),
            "settings_builds": int(_SETTINGS_CACHE.get("builds") or 0),
            "policy_hits": int(_POLICY_STATS["hits"]),
            "policy_loads": int(_POLICY_STATS["loads"]),
        }


def clear_runtime_snapshot_cache() -> None:
    with _LOCK:
        _SETTINGS_CACHE.update({"key": None, "snapshot": None})
        _POLICY_CACHE.clear()
