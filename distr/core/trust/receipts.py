"""Signed, hash-chained Trust Receipt ledger for WorkItems and chunks.

Receipts are local append-only JSONL under ``DECISIONS_TRUST_DIR`` (default
``${DECISIONS_DB_DIR:-~/.decisions}/trust``). Under pytest the ledger is a
no-op unless ``DECISIONS_TRUST_DIR`` is explicitly set, so ordinary tests never
touch the real store.
"""
from __future__ import annotations

import copy
import hashlib
import hmac
import json
import os
import secrets
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from .evidence import acceptance_coverage, evidence_from_state, evidence_summary
from .provenance import cost_snapshot, recon_hit

LOCK = threading.RLock()
GENESIS_HASH = "0" * 64
RECEIPT_SCHEMA = 1
_receipts_cache: dict[str, Any] = {"key": None, "rows": [], "hits": 0, "reads": 0}
_chain_cache: dict[str, Any] = {"key": None, "result": None, "hits": 0, "builds": 0}


def _file_key(path: Path) -> tuple:
    try:
        stat = path.stat()
        return (str(path), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
    except OSError:
        return (str(path), 0, 0, 0, 0)


def cache_stats() -> dict[str, int]:
    with LOCK:
        return {
            "receipt_hits": int(_receipts_cache.get("hits") or 0),
            "receipt_reads": int(_receipts_cache.get("reads") or 0),
            "cached_receipts": len(_receipts_cache.get("rows") or []),
            "verify_hits": int(_chain_cache.get("hits") or 0),
            "verify_builds": int(_chain_cache.get("builds") or 0),
        }


def invalidate_receipt_caches(*, reset_stats: bool = True) -> None:
    with LOCK:
        _receipts_cache.update({"key": None, "rows": []})
        _chain_cache.update({"key": None, "result": None})
        if reset_stats:
            _receipts_cache.update({"hits": 0, "reads": 0})
            _chain_cache.update({"hits": 0, "builds": 0})


def _cached_receipts(path: Path) -> list[dict[str, Any]]:
    key = _file_key(path)
    with LOCK:
        if _receipts_cache.get("key") == key:
            _receipts_cache["hits"] = int(_receipts_cache.get("hits") or 0) + 1
            return list(_receipts_cache.get("rows") or [])
    rows: list[dict[str, Any]] = []
    if path.is_file():
        try:
            for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if isinstance(row, dict):
                    rows.append(row)
        except OSError:
            rows = []
    with LOCK:
        _receipts_cache.update({
            "key": key, "rows": rows,
            "reads": int(_receipts_cache.get("reads") or 0) + 1,
        })
    return list(rows)


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def trust_root() -> Path:
    explicit = os.environ.get("DECISIONS_TRUST_DIR", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    base = os.environ.get("DECISIONS_DB_DIR", "").strip() or os.path.expanduser("~/.decisions")
    return Path(base).expanduser() / "trust"


def ledger_path() -> Path:
    return trust_root() / "receipts.jsonl"


def receipts_enabled() -> bool:
    if os.environ.get("DECISIONS_TRUST_DIR", "").strip():
        return True
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return False
    return True


def signing_key() -> bytes:
    configured = os.environ.get("DECISIONS_TRUST_SIGNING_KEY", "").strip()
    if configured:
        return configured.encode("utf-8")
    root = trust_root()
    root.mkdir(parents=True, exist_ok=True)
    path = root / "signing.key"
    if path.is_file():
        try:
            key = path.read_bytes()
            if key:
                return key
        except OSError:
            pass
    key = secrets.token_bytes(32)
    try:
        fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return path.read_bytes()
    try:
        os.write(fd, key)
    finally:
        os.close(fd)
    return key


def _canonical(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _hash_record(record_without_hash: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical(record_without_hash).encode("utf-8")).hexdigest()


def _sign(receipt_hash: str) -> str:
    return hmac.new(signing_key(), receipt_hash.encode("utf-8"), hashlib.sha256).hexdigest()


def _last_record(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        with path.open("rb") as stream:
            stream.seek(0, os.SEEK_END)
            size = stream.tell()
            start = max(0, size - 131_072)
            stream.seek(start)
            chunk = stream.read().decode("utf-8", errors="replace")
        lines = [line.strip() for line in chunk.splitlines() if line.strip()]
        for line in reversed(lines):
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict):
                return row
    except OSError:
        return None
    return None


def append_receipt(
    event_type: str,
    payload: dict[str, Any],
    *,
    work_item_id: str = "",
    chunk_id: str = "",
    chat_id: int | None = None,
    thread_id: int | None = None,
    project_id: int | None = None,
    ticket_id: int | None = None,
    receipt_id: str | None = None,
) -> dict[str, Any] | None:
    """Append one signed/hash-chained receipt. Returns the record or None when disabled."""
    if not receipts_enabled():
        return None
    body = {
        "schema": RECEIPT_SCHEMA,
        "receipt_id": receipt_id or f"tr-{uuid.uuid4().hex[:16]}",
        "event": str(event_type or "event")[:80],
        "created_at": _now_iso(),
        "work_item_id": str(work_item_id or ""),
        "chunk_id": str(chunk_id or ""),
        "chat_id": int(chat_id) if chat_id is not None else None,
        "thread_id": int(thread_id) if thread_id is not None else None,
        "project_id": int(project_id) if project_id is not None else None,
        "ticket_id": int(ticket_id) if ticket_id is not None else None,
        "payload": payload if isinstance(payload, dict) else {"value": payload},
    }
    with LOCK:
        path = ledger_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        previous = _last_record(path)
        prev_hash = str(previous.get("hash") or GENESIS_HASH) if previous else GENESIS_HASH
        record = {**body, "prev_hash": prev_hash}
        record_hash = _hash_record(record)
        record["hash"] = record_hash
        record["signature"] = _sign(record_hash)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(_canonical(record) + "\n")
            stream.flush()
            try:
                os.fsync(stream.fileno())
            except OSError:
                pass
        invalidate_receipt_caches(reset_stats=False)
    try:
        from distr.core.workflow.thread_state import invalidate_thread_state_cache

        invalidate_thread_state_cache(chat_id if chat_id is not None else thread_id)
    except Exception:
        pass
    try:
        from distr.core.workflow.queue_metrics import record_event

        record_event(
            "trust_receipt_created",
            receipt_id=record["receipt_id"],
            receipt_event=record["event"],
            work_item_id=record["work_item_id"],
            chunk_id=record["chunk_id"],
            hash=record_hash,
        )
    except Exception:
        pass
    return record


def verify_receipt_chain(path: str | Path | None = None) -> dict[str, Any]:
    """Verify prev_hash chaining, content hashes and signatures (cached by file revision)."""
    target = Path(path) if path else ledger_path()
    if not target.is_file():
        return {"ok": True, "count": 0, "errors": [], "head": GENESIS_HASH}
    try:
        key_hash = hashlib.sha256(signing_key()).hexdigest()[:16]
    except Exception:
        key_hash = ""
    cache_key = (_file_key(target), key_hash)
    with LOCK:
        if _chain_cache.get("key") == cache_key and isinstance(_chain_cache.get("result"), dict):
            _chain_cache["hits"] = int(_chain_cache.get("hits") or 0) + 1
            return copy.deepcopy(_chain_cache["result"])
    errors: list[str] = []
    expected_prev = GENESIS_HASH
    head = GENESIS_HASH
    count = 0
    key = signing_key()
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return {"ok": False, "count": 0, "errors": [f"cannot read ledger: {exc}"], "head": GENESIS_HASH}
    for number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            errors.append(f"line {number}: invalid JSON")
            continue
        if not isinstance(record, dict):
            errors.append(f"line {number}: receipt is not an object")
            continue
        count += 1
        prev = str(record.get("prev_hash") or "")
        if prev != expected_prev:
            errors.append(f"line {number}: prev_hash does not match chain")
        claimed_hash = str(record.get("hash") or "")
        without = {key: value for key, value in record.items() if key not in {"hash", "signature"}}
        actual_hash = _hash_record(without)
        if claimed_hash != actual_hash:
            errors.append(f"line {number}: content hash does not match")
        expected_sig = hmac.new(key, claimed_hash.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(str(record.get("signature") or ""), expected_sig):
            errors.append(f"line {number}: signature does not match")
        expected_prev = claimed_hash
        head = claimed_hash
    result = {"ok": not errors, "count": count, "errors": errors, "head": head}
    with LOCK:
        _chain_cache["key"] = cache_key
        _chain_cache["result"] = copy.deepcopy(result)
        _chain_cache["builds"] = int(_chain_cache.get("builds") or 0) + 1
    return result


def verify_chain_offline(records: Iterable[Any], *, key: bytes | None = None) -> dict[str, Any]:
    """Replay a receipt chain from exported records (no ledger file or local key needed)."""
    signing = key if key is not None else signing_key()
    errors: list[str] = []
    expected_prev = GENESIS_HASH
    head = GENESIS_HASH
    count = 0
    for number, record in enumerate(records if isinstance(records, (list, tuple)) else list(records), start=1):
        if isinstance(record, str):
            try:
                record = json.loads(record)
            except ValueError:
                errors.append(f"line {number}: invalid JSON")
                continue
        if not isinstance(record, dict):
            errors.append(f"line {number}: receipt is not an object")
            continue
        count += 1
        prev = str(record.get("prev_hash") or "")
        if prev != expected_prev:
            errors.append(f"line {number}: prev_hash does not match chain")
        claimed_hash = str(record.get("hash") or "")
        without = {k: v for k, v in record.items() if k not in {"hash", "signature"}}
        if claimed_hash != _hash_record(without):
            errors.append(f"line {number}: content hash does not match")
        expected_sig = hmac.new(signing, claimed_hash.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(str(record.get("signature") or ""), expected_sig):
            errors.append(f"line {number}: signature does not match")
        expected_prev = claimed_hash
        head = claimed_hash
    return {"ok": not errors, "count": count, "errors": errors, "head": head}


def load_receipts(
    *,
    work_item_id: str | None = None,
    chunk_id: str | None = None,
    event_type: str | None = None,
    limit: int | None = None,
    path: str | Path | None = None,
) -> list[dict[str, Any]]:
    target = Path(path) if path else ledger_path()
    if not target.is_file():
        return []
    rows = _cached_receipts(target)
    filtered: list[dict[str, Any]] = []
    for row in rows:
        if work_item_id is not None and str(row.get("work_item_id") or "") != str(work_item_id):
            continue
        if chunk_id is not None and str(row.get("chunk_id") or "") != str(chunk_id):
            continue
        if event_type is not None and str(row.get("event") or "") != str(event_type):
            continue
        filtered.append(row)
    return filtered[-int(limit):] if limit else filtered


def work_item_required_claims(work_item: dict[str, Any]) -> list[str]:
    acceptance = [str(item).strip() for item in (work_item.get("acceptance") or []) if str(item).strip()]
    if acceptance:
        return acceptance
    claims: list[str] = []
    for chunk in work_item.get("chunks") or []:
        if not isinstance(chunk, dict):
            continue
        for claim in chunk.get("evidence_required") or chunk.get("checks") or []:
            text = str(claim).strip()
            if text and text not in claims:
                claims.append(text)
    return claims


def record_chunk_receipt(
    work_item: dict[str, Any],
    chunk: dict[str, Any],
    *,
    passed: bool,
    evidence: Iterable[dict[str, Any]] | None = None,
    verification: dict[str, Any] | None = None,
    provenance: dict[str, Any] | None = None,
    cost: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    evidence_items = [item for item in (evidence or []) if isinstance(item, dict)]
    result = chunk.get("result") if isinstance(chunk.get("result"), dict) else {}
    claims = work_item_required_claims(work_item)
    payload = {
        "work_item_id": str(work_item.get("id") or ""),
        "chunk_id": str(chunk.get("id") or ""),
        "chunk_title": str(chunk.get("title") or ""),
        "passed": bool(passed),
        "status": str(chunk.get("status") or ("passed" if passed else "failed")),
        "goal": str(chunk.get("goal") or chunk.get("title") or "")[:1000],
        "allowed_paths": list(chunk.get("allowed_paths") or []),
        "depth": str(chunk.get("depth") or work_item.get("depth") or ""),
        "risk": str(chunk.get("risk") or work_item.get("risk") or ""),
        "summary": str(result.get("summary") or "")[:2000],
        "error": str(result.get("error") or "")[:2000],
        "verification": verification if isinstance(verification, dict) else None,
        "evidence": evidence_items,
        "evidence_summary": evidence_summary(evidence_items),
        "acceptance_coverage": acceptance_coverage(claims, evidence_items),
        "provenance": provenance if isinstance(provenance, dict) else {},
        "cost": cost if isinstance(cost, dict) else {},
        "contract_id": str((work_item.get("trust_contract") or {}).get("id") or ""),
        "recorded_at": _now_iso(),
    }
    receipt = append_receipt(
        "chunk_completed" if passed else "chunk_failed",
        payload,
        work_item_id=str(work_item.get("id") or ""),
        chunk_id=str(chunk.get("id") or ""),
        chat_id=work_item.get("thread_id"),
        thread_id=work_item.get("thread_id"),
        project_id=work_item.get("project_id"),
        ticket_id=work_item.get("ticket_id"),
    )
    if receipt is not None:
        chunk["trust_receipt_id"] = receipt["receipt_id"]
    return receipt


def record_work_item_receipt(
    work_item: dict[str, Any],
    *,
    states: Iterable[dict[str, Any]] | None = None,
    evidence_items: Iterable[dict[str, Any]] | None = None,
    provenance: dict[str, Any] | None = None,
    cost: dict[str, Any] | None = None,
    compiled: bool = False,
) -> dict[str, Any] | None:
    """Append the WorkItem completion/compilation receipt with full acceptance coverage."""
    typed = [item for item in (evidence_items or []) if isinstance(item, dict)]
    for chunk in work_item.get("chunks") or []:
        if not isinstance(chunk, dict):
            continue
        for item in chunk.get("evidence_items") or []:
            if isinstance(item, dict) and item.get("id") not in {row.get("id") for row in typed}:
                typed.append(item)
    if states:
        for item in evidence_from_state(list(states)):
            if item.get("id") not in {row.get("id") for row in typed}:
                typed.append(item)
    claims = work_item_required_claims(work_item)
    coverage = acceptance_coverage(claims, typed)
    changed_paths: list[str] = []
    for chunk in work_item.get("chunks") or []:
        if not isinstance(chunk, dict):
            continue
        for path in chunk.get("changed_paths") or []:
            text = str(path or "").strip()
            if text and text not in changed_paths:
                changed_paths.append(text)
    if not changed_paths:
        changed_paths = list((work_item.get("recon_hit") or {}).get("actual") or []) if isinstance(work_item.get("recon_hit"), dict) else []
    payload = {
        "work_item_id": str(work_item.get("id") or ""),
        "title": str(work_item.get("title") or ""),
        "goal": str(work_item.get("goal") or "")[:2000],
        "state": str(work_item.get("state") or ""),
        "altitude": work_item.get("altitude"),
        "depth": work_item.get("depth"),
        "risk": work_item.get("risk"),
        "complexity": work_item.get("complexity"),
        "first_pass": work_item.get("first_pass"),
        "rework_count": int(work_item.get("rework_count") or 0),
        "rework_history": list(work_item.get("rework_history") or [])[-20:],
        "contract": work_item.get("trust_contract"),
        "chunks": [
            {
                "id": chunk.get("id"), "title": chunk.get("title"), "status": chunk.get("status"),
                "review": chunk.get("review"), "changed_paths": list(chunk.get("changed_paths") or []),
                "trust_receipt_id": chunk.get("trust_receipt_id"),
            }
            for chunk in (work_item.get("chunks") or []) if isinstance(chunk, dict)
        ],
        "required_acceptance": claims,
        "acceptance_coverage": coverage,
        "evidence": typed,
        "evidence_summary": evidence_summary(typed),
        "provenance": provenance if isinstance(provenance, dict) else {},
        "recon_hit": work_item.get("recon_hit"),
        "changed_paths": changed_paths,
        "cost": cost if isinstance(cost, dict) else cost_snapshot(project_id=work_item.get("project_id")),
        "recorded_at": _now_iso(),
    }
    receipt = append_receipt(
        "work_item_compiled" if compiled else ("work_item_completed" if str(work_item.get("state") or "") == "done" else "work_item_blocked"),
        payload,
        work_item_id=str(work_item.get("id") or ""),
        chat_id=work_item.get("thread_id"),
        thread_id=work_item.get("thread_id"),
        project_id=work_item.get("project_id"),
        ticket_id=work_item.get("ticket_id"),
    )
    if receipt is not None:
        work_item["trust_receipt_id"] = receipt["receipt_id"]
    return receipt


def record_turn_receipt(
    *,
    chat_id: int,
    turn_id: int | None,
    contract: dict[str, Any] | None,
    passed: bool,
    summary: str = "",
    error: str = "",
    evidence: Iterable[dict[str, Any]] | None = None,
    provenance: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Receipt for a direct Development turn that has no WorkItem/chunk wrapper."""
    evidence_items = [item for item in (evidence or []) if isinstance(item, dict)]
    payload = {
        "chat_id": int(chat_id),
        "turn_id": int(turn_id) if turn_id is not None else None,
        "passed": bool(passed),
        "summary": str(summary or "")[:2000],
        "error": str(error or "")[:2000],
        "contract": contract,
        "evidence": evidence_items,
        "evidence_summary": evidence_summary(evidence_items),
        "provenance": provenance if isinstance(provenance, dict) else {},
        "recorded_at": _now_iso(),
    }
    return append_receipt(
        "turn_completed" if passed else "turn_failed",
        payload,
        chat_id=int(chat_id),
        thread_id=int(chat_id),
        work_item_id=str(contract.get("work_item_id") or "") if isinstance(contract, dict) else "",
    )
