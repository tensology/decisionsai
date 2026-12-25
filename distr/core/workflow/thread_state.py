"""Canonical cached read model for thread WorkItems and Trust Scorecards.

Routes (`GET tasks/{id}/trust`, work-item receipt) read from this model instead
of repeating command queries, receipt ledger scans and chain verification on
every browser refresh. Cache keys include the SQLite file signature and receipt
ledger signature, and writes invalidate the relevant entries explicitly.
"""
from __future__ import annotations

import copy
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_LOCK = threading.RLock()
_CACHE: dict[tuple, dict[str, Any]] = {}
_STATS = {"hits": 0, "misses": 0, "invalidations": 0}
_MAX_ENTRIES = 128


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _db_signature() -> tuple:
    try:
        from distr.core.db import engine

        database = getattr(getattr(engine, "url", None), "database", None)
        if not database or database == ":memory:":
            return ("memory", id(engine))
        parts = []
        for suffix in ("", "-wal", "-shm"):
            path = f"{database}{suffix}"
            try:
                stat = os.stat(path)
                parts.append((suffix, stat.st_mtime_ns, stat.st_size))
            except OSError:
                parts.append((suffix, 0, 0))
        return (str(database), *parts)
    except Exception:
        return ("unavailable",)


def _receipts_signature() -> tuple:
    try:
        from distr.core.trust.receipts import ledger_path

        path = ledger_path()
        stat = path.stat()
        return (str(path), stat.st_mtime_ns, stat.st_size, getattr(stat, "st_ino", 0))
    except OSError:
        try:
            from distr.core.trust.receipts import ledger_path

            return (str(ledger_path()), 0, 0, 0)
        except Exception:
            return ("none",)


def stats() -> dict[str, int]:
    with _LOCK:
        return {**_STATS, "entries": len(_CACHE)}


def clear_cache() -> None:
    with _LOCK:
        _CACHE.clear()


def invalidate_thread_state_cache(chat_id: int | None = None) -> None:
    with _LOCK:
        _STATS["invalidations"] += 1
        if chat_id is None:
            _CACHE.clear()
            return
        prefix = int(chat_id)
        for key in list(_CACHE):
            if int(key[0]) == prefix:
                _CACHE.pop(key, None)


def _cache_key(chat_id: int, work_item_id: str | None = None) -> tuple:
    return (int(chat_id), str(work_item_id or ""), _db_signature(), _receipts_signature())


def get_task_trust(chat_id: int, *, work_item_id: str | None = None) -> dict[str, Any]:
    key = _cache_key(chat_id, work_item_id)
    with _LOCK:
        cached = _CACHE.get(key)
        if cached is not None:
            _STATS["hits"] += 1
            return copy.deepcopy(cached)
        _STATS["misses"] += 1
    from distr.core.trust.receipts import load_receipts, verify_receipt_chain
    from distr.core.trust.scorecard import build_trust_scorecard, summarize_scorecards
    from distr.core.workflow.chunk_scheduler import list_thread_work_items

    items = list_thread_work_items(int(chat_id))
    if work_item_id:
        items = [item for item in items if str(item.get("id") or "") == str(work_item_id)]
    receipts = load_receipts()
    chain = verify_receipt_chain()
    if work_item_id and items:
        card = build_trust_scorecard(items[0], receipts=receipts, chain=chain)
        payload = {
            "scorecard": card,
            "work_items": [{
                "work_item_id": card["work_item_id"], "title": card["title"],
                "status": card["status"], "state": card["state"],
                "acceptance": {k: card["acceptance"].get(k) for k in ("ok", "required", "covered", "missing")},
                "proof": {"receipt_id": card["proof"]["receipt_id"], "chain_ok": card["proof"]["chain_ok"]},
            }],
            "chain": chain,
        }
    else:
        payload = summarize_scorecards(items, receipts=receipts, chain=chain)
    payload = {
        **payload,
        "chat_id": int(chat_id),
        "generated_at": _now_iso(),
        "cache_key": list(key[0:2]),
    }
    with _LOCK:
        if len(_CACHE) >= _MAX_ENTRIES:
            for old_key in list(_CACHE)[: max(1, len(_CACHE) // 2)]:
                _CACHE.pop(old_key, None)
        _CACHE[key] = copy.deepcopy(payload)
    return payload


def get_work_item_receipt(work_item_id: str) -> dict[str, Any]:
    """Receipt lookup reuses the cached ledger/chain readers (filtered by id)."""
    from distr.core.trust.receipts import load_receipts, verify_receipt_chain

    rows = load_receipts(work_item_id=str(work_item_id))
    return {
        "work_item_id": str(work_item_id),
        "receipt": rows[-1] if rows else None,
        "receipts": rows,
        "chain": verify_receipt_chain(),
    }


def get_thread_context(chat_id: int) -> dict[str, Any]:
    """One call for the UI: thread summary + latest WorkItem/trust status."""
    trust = get_task_trust(int(chat_id))
    score = trust.get("scorecard") or {}
    return {
        "chat_id": int(chat_id),
        "work_item_id": score.get("work_item_id") or "",
        "status": score.get("status") or "incomplete",
        "chain_ok": bool((trust.get("chain") or {}).get("ok", True)),
        "work_items": trust.get("work_items") or [],
    }
