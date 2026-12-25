"""Per-symbol / per-file leases with TTL (JSON ledger under the trust store)."""

from __future__ import annotations

import json
import os
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

_LOCK = threading.RLock()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def ledger_path() -> Path:
    explicit = (os.environ.get("DECISIONS_FLEET_LEASES") or "").strip()
    if explicit:
        return Path(explicit)
    try:
        from distr.core.trust.receipts import trust_root

        return trust_root() / "fleet_leases.json"
    except Exception:
        return Path(__file__).resolve().parents[3] / ".decisions" / "fleet_leases.json"


@contextmanager
def _locked(path: Path):
    with _LOCK:
        handle = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(path.with_suffix(path.suffix + ".lock"), "a+")
            try:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            except Exception:
                pass
        except OSError:
            handle = None
        try:
            yield
        finally:
            if handle is not None:
                try:
                    import fcntl

                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except Exception:
                    pass
                handle.close()


def _load(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"schema": 1, "leases": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("leases"), dict):
            return data
    except Exception:
        pass
    return {"schema": 1, "leases": {}}


def _save(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + f".{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def normalise_keys(keys: Iterable[str]) -> list[str]:
    out: list[str] = []
    for raw in keys or []:
        key = str(raw or "").strip().lower()
        if not key:
            continue
        if not key.startswith(("file:", "symbol:")):
            key = f"file:{key}"
        if key not in out:
            out.append(key)
    return sorted(out)


class LeaseStore:
    """Atomic all-or-nothing lease acquisition with TTL; expired leases are swept on access."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else ledger_path()

    def _sweep(self, data: dict[str, Any], now_ts: float) -> list[str]:
        expired: list[str] = []
        for key, lease in list((data.get("leases") or {}).items()):
            if float(lease.get("expires_ts") or 0.0) <= now_ts:
                expired.append(key)
                data["leases"].pop(key, None)
        return expired

    def active(self, *, now_ts: float | None = None) -> dict[str, dict[str, Any]]:
        now_ts = time.time() if now_ts is None else now_ts
        with _locked(self.path):
            data = _load(self.path)
            self._sweep(data, now_ts)
            return {k: dict(v) for k, v in (data.get("leases") or {}).items()}

    def acquire(self, agent_id: str, keys: Iterable[str], *, ttl_seconds: int = 3600, card_id: str = "") -> dict[str, Any]:
        now = _now()
        now_ts = time.time()
        wanted = normalise_keys(keys)
        with _locked(self.path):
            data = _load(self.path)
            self._sweep(data, now_ts)
            leases: dict[str, Any] = data.setdefault("leases", {})
            conflicts = []
            for key in wanted:
                holder = leases.get(key)
                if holder and str(holder.get("agent_id")) != str(agent_id):
                    conflicts.append({"key": key, "held_by": holder.get("agent_id"),
                                      "expires_at": holder.get("expires_at")})
            if conflicts:
                return {"ok": False, "granted": [], "conflicts": conflicts, "agent_id": agent_id}
            expires_ts = now_ts + max(1, int(ttl_seconds))
            for key in wanted:
                leases[key] = {
                    "agent_id": str(agent_id), "card_id": str(card_id or ""), "key": key,
                    "acquired_at": _iso(now), "expires_at": _iso(datetime.fromtimestamp(expires_ts, tz=timezone.utc)),
                    "expires_ts": round(expires_ts, 3), "ttl_seconds": int(ttl_seconds),
                }
            _save(self.path, data)
            return {"ok": True, "granted": wanted, "conflicts": [], "agent_id": agent_id,
                    "expires_at": _iso(datetime.fromtimestamp(expires_ts, tz=timezone.utc))}

    def release(self, agent_id: str, keys: Iterable[str] | None = None) -> dict[str, Any]:
        wanted = set(normalise_keys(keys)) if keys is not None else None
        with _locked(self.path):
            data = _load(self.path)
            leases = data.setdefault("leases", {})
            released = []
            for key, lease in list(leases.items()):
                if str(lease.get("agent_id")) != str(agent_id):
                    continue
                if wanted is not None and key not in wanted:
                    continue
                released.append(key)
                leases.pop(key, None)
            _save(self.path, data)
            return {"released": sorted(released), "agent_id": str(agent_id)}
