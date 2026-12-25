"""Checksum-bound propose-and-confirm for mutations (Trust Kernel v2).

Ported in spirit from Google Ads MCP's ``propose_and_confirm``: a mutating
operation is first rendered as a human-readable change list, hashed with a
length-prefixed canonical serialization, and sealed with an HMAC token bound to
(tool, args, session, expiry). Execution requires presenting that exact token;
the token is single-use and fails closed on replay, expiry, argument tampering,
cross-session reuse or signature mismatch.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

DEFAULT_TTL_SECONDS = 300
MAX_TTL_SECONDS = 3600
_STATE_LOCK = threading.RLock()


@contextmanager
def _locked_state(path: Path):
    """Serialize token-store read/modify/write across threads and processes."""
    with _STATE_LOCK:
        handle = None
        try:
            lock_path = path.with_suffix(path.suffix + ".lock")
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            handle = open(lock_path, "a+")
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


def _tmp_sibling(path: Path) -> Path:
    return path.with_name(path.name + "." + uuid.uuid4().hex[:8] + ".tmp")


class ProposeConfirmError(RuntimeError):
    """A mutation token failed verification (fail closed)."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None):
        self.code = code
        self.details = dict(details or {})
        super().__init__(f"{code}: {message}")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _state_path() -> Path:
    explicit = (os.environ.get("DECISIONS_PROPOSE_CONFIRM_PATH") or "").strip()
    if explicit:
        return Path(explicit)
    try:
        from .receipts import trust_root

        return trust_root() / "propose_confirm.json"
    except Exception:
        return Path(os.path.expanduser("~/.decisions/trust/propose_confirm.json"))


@dataclass
class ChangeItem:
    target: str
    action: str
    detail: str = ""
    before: Any = None
    after: Any = None

    def render(self) -> str:
        lines = [f"- {self.action.upper()} {self.target}"]
        if self.detail:
            lines.append(f"  {self.detail}")
        if self.before is not None or self.after is not None:
            lines.append(f"  before: {self.before!r}")
            lines.append(f"  after : {self.after!r}")
        return "\n".join(lines)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def normalize_for_checksum(value: Any) -> Any:
    """Canonicalise arbitrary values (sorted keys, stable scalars) for hashing."""
    if isinstance(value, dict):
        return {str(k): normalize_for_checksum(value[k]) for k in sorted(value, key=lambda x: str(x))}
    if isinstance(value, (list, tuple)):
        return [normalize_for_checksum(v) for v in value]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return repr(value)
    return str(value)


def _length_prefixed(parts: Iterable[bytes]) -> bytes:
    out = bytearray()
    for part in parts:
        out += len(part).to_bytes(8, "big")
        out += part
    return bytes(out)


def serialize_operation_for_checksum(operation: dict[str, Any] | Any) -> bytes:
    """Deterministic, unambiguous serialization used for checksums/HMACs."""
    if not isinstance(operation, dict):
        operation = {"value": operation}
    parts: list[bytes] = []
    for key in sorted(operation, key=lambda x: str(x)):
        parts.append(str(key).encode("utf-8"))
        parts.append(json.dumps(normalize_for_checksum(operation[key]), sort_keys=True, separators=(",", ":"),
                                default=str).encode("utf-8"))
    return _length_prefixed(parts)


def args_hash(tool: str, args: dict[str, Any] | None) -> str:
    material = serialize_operation_for_checksum({"tool": str(tool or ""), "args": args or {}})
    return hashlib.sha256(material).hexdigest()


def compute_checksum(tool: str, args_digest: str, items: list[ChangeItem], session_id: str) -> str:
    material = serialize_operation_for_checksum(
        {
            "tool": tool,
            "args_hash": args_digest,
            "session_id": session_id,
            "items": [i.to_dict() for i in items],
        }
    )
    return hashlib.sha256(material).hexdigest()


def render_change_list(tool: str, items: list[ChangeItem], *, checksum: str, expires_at: str,
                       session_id: str = "") -> str:
    lines = [f"PROPOSED CHANGE: {tool}", f"checksum: {checksum}"]
    if session_id:
        lines.append(f"session: {session_id}")
    lines.append(f"expires: {expires_at}")
    lines.append("changes:")
    lines.extend(i.render() for i in items)
    lines.append(f"confirm with: token {checksum[:16]}… (present the full token id)")
    return "\n".join(lines)


# ------------------------------------------------------------------ token store


def _load_state(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {"schema": 1, "tokens": {}}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {"schema": 1, "tokens": {}}
    if not isinstance(payload, dict) or not isinstance(payload.get("tokens"), dict):
        return {"schema": 1, "tokens": {}}
    return payload


def _save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = _tmp_sibling(path)
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _prune(state: dict[str, Any], *, now: datetime) -> None:
    tokens = state.get("tokens") or {}
    cutoff = now - timedelta(days=1)
    for token_id, rec in list(tokens.items()):
        try:
            expires = datetime.fromisoformat(str(rec.get("expires_at") or "").replace("Z", "+00:00"))
        except ValueError:
            expire_moment = cutoff
        else:
            expire_moment = expires if expires.tzinfo else expires.replace(tzinfo=timezone.utc)
        if expire_moment < cutoff and rec.get("used_at"):
            tokens.pop(token_id, None)


def _sign(material: str) -> str:
    from .receipts import signing_key

    return hmac.new(signing_key(), material.encode("utf-8"), hashlib.sha256).hexdigest()


# ------------------------------------------------------------------ API


def propose(
    tool: str,
    args: dict[str, Any] | None,
    items: list[ChangeItem] | Iterable[ChangeItem],
    *,
    session_id: str,
    ttl_seconds: int = DEFAULT_TTL_SECONDS,
    state_path: Path | None = None,
) -> dict[str, Any]:
    """Create a checksum-bound confirmation token for a mutation."""
    tool = str(tool or "").strip()
    if not tool:
        raise ValueError("tool is required")
    session = str(session_id or "").strip()
    if not session:
        raise ValueError("session_id is required")
    change_items = [i if isinstance(i, ChangeItem) else ChangeItem(**dict(i)) for i in (items or [])]
    if not change_items:
        raise ValueError("at least one ChangeItem is required")
    ttl = max(1, min(int(ttl_seconds or DEFAULT_TTL_SECONDS), MAX_TTL_SECONDS))

    digest = args_hash(tool, args or {})
    checksum = compute_checksum(tool, digest, change_items, session)
    now = _now()
    expires = now + timedelta(seconds=ttl)
    token_id = "pc-" + uuid.uuid4().hex[:16]
    record_without_sig = {
        "token_id": token_id,
        "tool": tool,
        "args_hash": digest,
        "checksum": checksum,
        "session_id": session,
        "items": [i.to_dict() for i in change_items],
        "readable": render_change_list(tool, change_items, checksum=checksum, expires_at=_iso(expires),
                                       session_id=session),
        "issued_at": _iso(now),
        "expires_at": _iso(expires),
        "used_at": None,
    }
    signature = _sign(json.dumps(record_without_sig, sort_keys=True, separators=(",", ":"), default=str))
    record = {**record_without_sig, "signature": signature}

    path = state_path or _state_path()
    with _locked_state(path):
        state = _load_state(path)
        _prune(state, now=now)
        state["tokens"][token_id] = record
        _save_state(path, state)

    _audit("proposed", record)
    return {
        "token_id": token_id,
        "checksum": checksum,
        "tool": tool,
        "session_id": session,
        "expires_at": record["expires_at"],
        "readable": record["readable"],
        "items": record["items"],
    }


def inspect_token(token_id: str, *, state_path: Path | None = None) -> dict[str, Any] | None:
    state = _load_state(state_path or _state_path())
    record = (state.get("tokens") or {}).get(str(token_id or "").strip())
    return dict(record) if isinstance(record, dict) else None


def confirm(
    token_id: str,
    *,
    tool: str,
    args: dict[str, Any] | None = None,
    session_id: str,
    state_path: Path | None = None,
) -> dict[str, Any]:
    """Verify and consume a mutation token. Raises ``ProposeConfirmError`` (fail closed)."""
    path = state_path or _state_path()
    with _locked_state(path):
        return _confirm_locked(token_id, tool=tool, args=args, session_id=session_id, path=path)


def _confirm_locked(
    token_id: str,
    *,
    tool: str,
    args: dict[str, Any] | None,
    session_id: str,
    path: Path,
) -> dict[str, Any]:
    state = _load_state(path)
    tokens = state.get("tokens") or {}
    key = str(token_id or "").strip()
    record = tokens.get(key)
    if not isinstance(record, dict):
        _audit("rejected", {"token_id": key, "reason": "invalid_token", "tool": tool})
        raise ProposeConfirmError("invalid_token", "unknown confirmation token")

    # signature first: any field mutation invalidates the token
    signature = str(record.get("signature") or "")
    without_sig = {k: v for k, v in record.items() if k != "signature"}
    expected = _sign(json.dumps(without_sig, sort_keys=True, separators=(",", ":"), default=str))
    if not hmac.compare_digest(signature, expected):
        _audit("rejected", {"token_id": key, "reason": "bad_signature", "tool": tool})
        raise ProposeConfirmError("bad_signature", "token signature does not match its contents")

    if record.get("used_at"):
        _audit("rejected", {"token_id": key, "reason": "replay", "tool": tool})
        raise ProposeConfirmError("replay", "token has already been used", details={"used_at": record["used_at"]})
    try:
        expires = datetime.fromisoformat(str(record.get("expires_at") or "").replace("Z", "+00:00"))
        if expires.tzinfo is None:
            expires = expires.replace(tzinfo=timezone.utc)
    except ValueError:
        raise ProposeConfirmError("invalid_token", "token has no valid expiry")
    if _now() >= expires:
        _audit("rejected", {"token_id": key, "reason": "expired", "tool": tool})
        raise ProposeConfirmError("expired", "token has expired", details={"expires_at": record["expires_at"]})

    if str(record.get("session_id") or "") != str(session_id or "").strip():
        _audit("rejected", {"token_id": key, "reason": "session_mismatch", "tool": tool})
        raise ProposeConfirmError("session_mismatch", "token was issued for a different session")
    if str(record.get("tool") or "") != str(tool or "").strip():
        _audit("rejected", {"token_id": key, "reason": "tool_mismatch", "tool": tool})
        raise ProposeConfirmError("tool_mismatch", "token was issued for a different tool")

    expected_args = args_hash(tool, args or {})
    if not hmac.compare_digest(str(record.get("args_hash") or ""), expected_args):
        _audit("rejected", {"token_id": key, "reason": "args_mismatch", "tool": tool})
        raise ProposeConfirmError("args_mismatch", "arguments differ from the confirmed change list")

    record["used_at"] = _iso(_now())
    # Re-sign the mutated record so a replay reports "replay" (not "bad_signature").
    unsigned = {k: v for k, v in record.items() if k != "signature"}
    record["signature"] = _sign(json.dumps(unsigned, sort_keys=True, separators=(",", ":"), default=str))
    tokens[key] = record
    state["tokens"] = tokens
    _save_state(path, state)
    _audit("confirmed", record)
    return {
        "token_id": key,
        "tool": record["tool"],
        "checksum": record["checksum"],
        "session_id": record["session_id"],
        "items": record["items"],
        "used_at": record["used_at"],
    }


def _audit(event: str, record: dict[str, Any]) -> None:
    try:
        from .audit import log_mutation_event

        log_mutation_event(event, {
            "token_id": record.get("token_id"),
            "tool": record.get("tool"),
            "checksum": record.get("checksum"),
            "session_id": record.get("session_id"),
            "reason": record.get("reason"),
            "used_at": record.get("used_at"),
            "expires_at": record.get("expires_at"),
        })
    except Exception:
        pass
    try:
        from .receipts import append_receipt

        if event in {"proposed", "confirmed"}:
            append_receipt(f"mutation_{event}", {
                "token_id": record.get("token_id"),
                "tool": record.get("tool"),
                "checksum": record.get("checksum"),
                "session_id": record.get("session_id"),
            })
    except Exception:
        pass
