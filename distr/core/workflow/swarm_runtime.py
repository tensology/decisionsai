"""Swarm Runtime: Shared Blackboard, File-Ownership Leases, Parallel Waves & Speculative Racing.

Elevates Development sub-agents from isolated serial helpers into coordinated
multi-agent swarms with:
1. ``SwarmBlackboard``: thread-scoped SQLite WAL message board for contracts,
   discoveries, interface changes, blockers, and blind-verifier verdicts.
2. ``FileLeaseTable``: atomic exclusive write-path leases so sibling builders
   in the same wave never collide on the same file.
3. ``run_swarm_wave``: parallel sharded fan-out with upfront lease checks and
   automatic blackboard logging.
4. ``race_subagents``: speculative racing of 2-3 approaches with instant
   cancellation of losing siblings once the first verified winner finishes.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Sequence

VALID_BOARD_KINDS = frozenset({
    "contract",
    "discovery",
    "interface_change",
    "blocker",
    "verdict",
    "status",
})


def default_swarm_db() -> Path:
    override = (os.environ.get("DECISIONS_SWARM_DB") or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path.home() / ".decisions" / "swarm_blackboard.db"


class SwarmBlackboard:
    """Thread-scoped SQLite WAL blackboard shared by coordinator and sibling workers."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.path = Path(db_path).expanduser().resolve() if db_path else default_swarm_db()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), timeout=30.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS swarm_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id INTEGER NOT NULL,
                author TEXT NOT NULL,
                kind TEXT NOT NULL,
                content TEXT NOT NULL,
                metadata TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL
            )
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_swarm_messages_chat_id ON swarm_messages(chat_id, id)"
        )
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "SwarmBlackboard":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def post(
        self,
        chat_id: int,
        author: str,
        kind: str,
        content: str,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_kind = str(kind or "status").strip().lower()
        if clean_kind not in VALID_BOARD_KINDS:
            clean_kind = "status"
        clean_author = str(author or "worker").strip()[:80] or "worker"
        clean_content = str(content or "").strip()
        if clean_kind != "contract":
            clean_content = clean_content[:4000]
        now = time.time()
        meta_json = json.dumps(metadata or {}, ensure_ascii=False, default=str)
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO swarm_messages(chat_id, author, kind, content, metadata, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (int(chat_id), clean_author, clean_kind, clean_content, meta_json, now),
            )
            self._conn.commit()
            row_id = int(cur.lastrowid or 0)
        return {
            "id": row_id,
            "chat_id": int(chat_id),
            "author": clean_author,
            "kind": clean_kind,
            "content": clean_content,
            "metadata": dict(metadata or {}),
            "created_at": now,
        }

    def read(
        self,
        chat_id: int,
        *,
        since_id: int = 0,
        kind: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        query = (
            "SELECT id, chat_id, author, kind, content, metadata, created_at "
            "FROM swarm_messages WHERE chat_id = ? AND id > ?"
        )
        params: list[Any] = [int(chat_id), int(since_id)]
        if kind:
            query += " AND kind = ?"
            params.append(str(kind).strip().lower())
        query += " ORDER BY id ASC LIMIT ?"
        params.append(max(1, min(500, int(limit))))
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                meta = json.loads(r["metadata"] or "{}")
            except Exception:
                meta = {}
            out.append({
                "id": int(r["id"]),
                "chat_id": int(r["chat_id"]),
                "author": str(r["author"]),
                "kind": str(r["kind"]),
                "content": str(r["content"]),
                "metadata": meta if isinstance(meta, dict) else {},
                "created_at": float(r["created_at"]),
            })
        return out

    def clear(self, chat_id: int) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM swarm_messages WHERE chat_id = ?", (int(chat_id),))
            self._conn.commit()
            return max(0, int(cur.rowcount or 0))


def _normalize_lease_path(path: str) -> str:
    clean = str(path or "").strip().replace("\\", "/")
    while clean.startswith("./"):
        clean = clean[2:]
    return clean.strip("/")


class FileLeaseTable:
    """Atomic exclusive write-path leases per Development thread."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._leases: dict[int, dict[str, str]] = {}

    def acquire(self, chat_id: int, worker_id: str, paths: Sequence[str]) -> dict[str, Any]:
        cid = int(chat_id)
        owner = str(worker_id or "").strip()
        if not owner:
            raise ValueError("worker_id is required")
        norm_paths = [p for p in (_normalize_lease_path(x) for x in paths) if p]
        with self._lock:
            table = self._leases.setdefault(cid, {})
            conflicts: dict[str, str] = {}
            for p in norm_paths:
                holder = table.get(p)
                if holder is not None and holder != owner:
                    conflicts[p] = holder
            if conflicts:
                return {"ok": False, "worker_id": owner, "conflicts": conflicts, "leased": []}
            for p in norm_paths:
                table[p] = owner
            return {"ok": True, "worker_id": owner, "conflicts": {}, "leased": norm_paths}

    def release(self, chat_id: int, worker_id: str, paths: Sequence[str] | None = None) -> int:
        cid = int(chat_id)
        owner = str(worker_id or "").strip()
        with self._lock:
            table = self._leases.get(cid)
            if not table:
                return 0
            if paths is None:
                to_drop = [p for p, h in table.items() if h == owner]
            else:
                norm = {_normalize_lease_path(x) for x in paths}
                to_drop = [p for p in norm if table.get(p) == owner]
            for p in to_drop:
                table.pop(p, None)
            if not table:
                self._leases.pop(cid, None)
            return len(to_drop)

    def active_leases(self, chat_id: int) -> dict[str, str]:
        with self._lock:
            return dict(self._leases.get(int(chat_id), {}))


_GLOBAL_LEASES = FileLeaseTable()


def get_global_file_leases() -> FileLeaseTable:
    return _GLOBAL_LEASES


def run_swarm_wave(
    chat_id: int,
    shards: Sequence[dict[str, Any]],
    *,
    runner: Callable[[dict[str, Any]], dict[str, Any]],
    max_workers: int | None = None,
    blackboard: SwarmBlackboard | None = None,
    lease_table: FileLeaseTable | None = None,
) -> dict[str, Any]:
    """Execute sharded swarm workers in parallel with exclusive file-ownership leases."""
    from distr.core.workflow.subagent_runtime import MAX_SWARM_SUBAGENTS

    shard_list = [dict(s) for s in shards if isinstance(s, dict)]
    if not shard_list:
        return {"ok": True, "all_passed": True, "results": [], "conflicts": {}}

    leases = lease_table or _GLOBAL_LEASES
    acquired_workers: list[str] = []

    # Upfront atomic lease reservation across all shards in the wave.
    for idx, shard in enumerate(shard_list):
        worker_id = str(shard.get("worker_id") or shard.get("role") or f"worker-{idx + 1}")
        shard["worker_id"] = worker_id
        owned_paths = list(shard.get("owned_paths") or ())
        if owned_paths:
            res = leases.acquire(chat_id, worker_id, owned_paths)
            if not res["ok"]:
                for prev in acquired_workers:
                    leases.release(chat_id, prev)
                if blackboard is not None:
                    blackboard.post(
                        chat_id,
                        worker_id,
                        "blocker",
                        f"File lease conflict on {sorted(res['conflicts'].keys())}",
                        metadata={"conflicts": res["conflicts"]},
                    )
                return {
                    "ok": False,
                    "all_passed": False,
                    "results": [],
                    "conflicts": res["conflicts"],
                }
            acquired_workers.append(worker_id)

    pool_cap = min(len(shard_list), int(max_workers or MAX_SWARM_SUBAGENTS))
    results_by_idx: dict[int, dict[str, Any]] = {}

    def _exec_one(index: int, shard: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        worker_id = shard["worker_id"]
        if blackboard is not None:
            blackboard.post(chat_id, worker_id, "status", f"Started shard: {shard.get('task', '')[:180]}")
        try:
            res = dict(runner(shard) or {})
            ok = bool(res.get("ok", res.get("status") == "completed"))
            res.setdefault("ok", ok)
            res["worker_id"] = worker_id
            if blackboard is not None:
                blackboard.post(
                    chat_id,
                    worker_id,
                    "discovery" if ok else "blocker",
                    str(res.get("summary") or ("completed" if ok else res.get("error") or "failed"))[:500],
                    metadata={"ok": ok},
                )
            return index, res
        except Exception as exc:
            err = {"ok": False, "worker_id": worker_id, "error": str(exc)}
            if blackboard is not None:
                blackboard.post(chat_id, worker_id, "blocker", f"Exception: {exc}")
            return index, err
        finally:
            leases.release(chat_id, worker_id)

    with ThreadPoolExecutor(max_workers=max(1, pool_cap), thread_name_prefix="swarm-wave") as pool:
        futures = [pool.submit(_exec_one, i, s) for i, s in enumerate(shard_list)]
        for fut in as_completed(futures):
            idx, res = fut.result()
            results_by_idx[idx] = res

    ordered = [results_by_idx[i] for i in range(len(shard_list))]
    all_passed = all(bool(r.get("ok")) for r in ordered)
    return {
        "ok": all_passed,
        "all_passed": all_passed,
        "results": ordered,
        "conflicts": {},
    }


def race_subagents(
    chat_id: int,
    strategies: Sequence[dict[str, Any]],
    *,
    runner: Callable[[dict[str, Any], threading.Event], dict[str, Any]],
    verifier: Callable[[dict[str, Any]], bool] | None = None,
    blackboard: SwarmBlackboard | None = None,
) -> dict[str, Any]:
    """Speculatively race strategies in parallel; keep the first verified winner and cancel losers."""
    items = [dict(s) for s in strategies if isinstance(s, dict)]
    if not items:
        return {"ok": False, "winner": None, "losers": [], "cancelled_count": 0}

    cancel_event = threading.Event()
    winner: dict[str, Any] | None = None
    losers: list[dict[str, Any]] = []

    def _run_candidate(idx: int, strategy: dict[str, Any]) -> dict[str, Any]:
        worker_id = str(strategy.get("worker_id") or strategy.get("role") or f"racer-{idx + 1}")
        strategy["worker_id"] = worker_id
        try:
            res = dict(runner(strategy, cancel_event) or {})
            res["worker_id"] = worker_id
            return res
        except Exception as exc:
            return {"ok": False, "worker_id": worker_id, "error": str(exc)}

    pool = ThreadPoolExecutor(max_workers=len(items), thread_name_prefix="swarm-race")
    futures = [pool.submit(_run_candidate, i, item) for i, item in enumerate(items)]
    try:
        for fut in as_completed(futures):
            res = fut.result()
            passed = bool(verifier(res)) if callable(verifier) else bool(res.get("ok"))
            if winner is None and passed:
                winner = res
                cancel_event.set()
                if blackboard is not None:
                    blackboard.post(
                        chat_id,
                        res["worker_id"],
                        "verdict",
                        f"Speculative race winner: {res['worker_id']}",
                        metadata={"winner": res["worker_id"]},
                    )
                break
            else:
                losers.append(res)
    finally:
        cancel_event.set()
        cancelled_count = sum(1 for f in futures if not f.done())
        pool.shutdown(wait=False, cancel_futures=True)

    return {
        "ok": winner is not None,
        "winner": winner,
        "losers": losers,
        "cancelled_count": cancelled_count,
    }


def run_distributed_wave(chat_id, relay, tasks, *, cancelled=None, blackboard=None):
    """Run bounded worker operations inside existing Swarm lease and logging rules."""
    def run(shard):
        artifact = relay.execute(shard["job"], cancelled=cancelled)
        passed = artifact["operations"] != ["json-test"] or artifact["output"] == "true"
        return dict(ok=passed, artifact=artifact, summary=artifact["digest"])

    shards = [dict(worker_id=t["shard"], task=t["operation"], job=t,
                   owned_paths=t.get("owned_paths", ())) for t in tasks]
    return run_swarm_wave(chat_id, shards, runner=run, blackboard=blackboard)
