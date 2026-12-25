"""Typed, bounded durable state for a workspace entity.

The companion store originally kept continuity in an append-only ``handoff.md``
plus a raw ``ledger.jsonl``. That grows without bound and forces every new
thread to re-read a diary. This module stores the durable facts as typed,
compacted records in ``memory/state.json``:

- ``decisions``  — chosen direction with rationale (supersedable)
- ``invariants`` — rules that must not be broken, plus the failure that made them
- ``open_work``  — in-flight items with next action
- ``evidence``   — claims bound to a re-runnable command and its result
- ``facts`` / ``risks`` / ``blockers`` — short lists

Every write is compacted and capped, so brief compilation stays constant-size
regardless of how long the project lives.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Iterable

from .paths import LEDGER_FILE, STATE_FILE, companion_memory_file

SCHEMA_VERSION = 1

# Newest entries are kept when a list exceeds its cap.
LIMITS: dict[str, int] = {
    "decisions": 60,
    "invariants": 80,
    "open_work": 30,
    "evidence": 100,
    "facts": 60,
    "risks": 40,
    "blockers": 40,
}
LIST_FIELDS = tuple(LIMITS)
PASSED_RESULTS = {"passed", "pass", "ok", "green", "verified"}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _clean(value: Any, *, limit: int = 2000) -> str:
    return " ".join(str(value or "").split())[:limit]


def _key(value: Any) -> str:
    return _clean(value, limit=4000).casefold()


def _stable_id(prefix: str, *parts: Any) -> str:
    raw = "\x1f".join(_key(p) for p in parts)
    return f"{prefix}-{hashlib.sha1(raw.encode('utf-8')).hexdigest()[:8]}"


def _str_list(value: Any, *, limit: int = 20, item_limit: int = 1000) -> list[str]:
    if value in (None, ""):
        return []
    items = value if isinstance(value, (list, tuple, set)) else [value]
    out: list[str] = []
    for item in items:
        clean = _clean(item, limit=item_limit)
        if clean and clean not in out:
            out.append(clean)
        if len(out) >= limit:
            break
    return out


def state_path(entity_type: str, entity_id: int | str):
    return companion_memory_file(entity_type, entity_id, STATE_FILE)  # type: ignore[arg-type]


def default_state(entity_type: str, entity_id: int | str) -> dict[str, Any]:
    return {
        "schema": SCHEMA_VERSION,
        "entity_type": str(entity_type),
        "entity_id": str(entity_id),
        "updated_at": _utc_now_iso(),
        **{field: [] for field in LIST_FIELDS},
    }


def _normalize_decision(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, str):
        raw = {"text": raw}
    if not isinstance(raw, dict):
        return None
    text = _clean(raw.get("text"))
    if not text:
        return None
    return {
        "id": _clean(raw.get("id")) or _stable_id("d", text),
        "date": _clean(raw.get("date") or raw.get("ts") or raw.get("created_at"), limit=40),
        "text": text,
        "rationale": _clean(raw.get("rationale"), limit=1000),
        "status": _clean(raw.get("status") or "active", limit=20).lower(),
        "supersedes": _clean(raw.get("supersedes"), limit=40) or None,
    }


def _normalize_invariant(raw: Any) -> dict[str, Any] | None:
    if isinstance(raw, str):
        raw = {"rule": raw}
    if not isinstance(raw, dict):
        return None
    rule = _clean(raw.get("rule") or raw.get("text"))
    if not rule:
        return None
    return {
        "id": _clean(raw.get("id")) or _stable_id("i", rule),
        "rule": rule,
        "source": _clean(raw.get("source"), limit=1000),
        "created_at": _clean(raw.get("created_at") or raw.get("date"), limit=40),
    }


def _normalize_open_work(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    title = _clean(raw.get("title") or raw.get("summary"))
    if not title:
        return None
    ticket = raw.get("ticket_id")
    ticket_id: int | None
    try:
        ticket_id = int(ticket) if ticket not in (None, "") else None
    except (TypeError, ValueError):
        ticket_id = None
    return {
        "id": _clean(raw.get("id")) or _stable_id("w", ticket_id if ticket_id is not None else title, title),
        "ticket_id": ticket_id,
        "title": title,
        "status": _clean(raw.get("status") or "in_progress", limit=30).lower(),
        "next_action": _clean(raw.get("next_action"), limit=1000),
        "claims": _str_list(raw.get("claims") or raw.get("required_claims")),
        "updated_at": _clean(raw.get("updated_at") or raw.get("date"), limit=40),
    }


def _normalize_evidence(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    claim = _clean(raw.get("claim"))
    if not claim:
        return None
    result = _clean(raw.get("result") or "passed", limit=30).lower()
    command = _clean(raw.get("command"), limit=1000)
    commit = _clean(raw.get("commit"), limit=80)
    return {
        "id": _clean(raw.get("id")) or _stable_id("e", claim, command, result, commit),
        "claim": claim,
        "command": command,
        "result": result,
        "commit": commit,
        "artifacts": _str_list(raw.get("artifacts")),
        "verified_at": _clean(raw.get("verified_at") or raw.get("ts"), limit=40),
    }


def _normalize_note(raw: Any) -> str | None:
    if isinstance(raw, dict):
        raw = raw.get("text") or raw.get("message") or raw.get("note")
    text = _clean(raw)
    return text or None


def normalize_state(
    raw: dict[str, Any] | None,
    entity_type: str,
    entity_id: int | str,
) -> dict[str, Any]:
    """Return a well-formed state dict, tolerating partial/corrupt inputs."""
    data = raw if isinstance(raw, dict) else {}
    state = default_state(entity_type, entity_id)
    state["updated_at"] = _clean(data.get("updated_at"), limit=40) or state["updated_at"]

    for field, normalizer in (
        ("decisions", _normalize_decision),
        ("invariants", _normalize_invariant),
        ("open_work", _normalize_open_work),
        ("evidence", _normalize_evidence),
    ):
        items: list[dict[str, Any]] = []
        for item in data.get(field) or []:
            normalized = normalizer(item)
            if normalized:
                items.append(normalized)
        state[field] = items

    for field in ("facts", "risks", "blockers"):
        notes: list[str] = []
        for item in data.get(field) or []:
            note = _normalize_note(item)
            if note:
                notes.append(note)
        state[field] = notes

    return state


def load_state(entity_type: str, entity_id: int | str) -> dict[str, Any]:
    path = state_path(entity_type, entity_id)
    if not path.is_file():
        return default_state(entity_type, entity_id)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default_state(entity_type, entity_id)
    return normalize_state(raw, entity_type, entity_id)


def _dedupe_by(items: Iterable[dict[str, Any]], key_fn) -> list[dict[str, Any]]:
    """Collapse duplicates, keeping the newest (last) entry at its position."""
    order: list[str] = []
    latest: dict[str, dict[str, Any]] = {}
    for item in items:
        key = key_fn(item)
        if key not in latest:
            order.append(key)
        latest[key] = item
    return [latest[key] for key in order]


def compact_state(state: dict[str, Any]) -> dict[str, Any]:
    """Dedupe and cap every list, keeping newest entries. Mutates and returns."""
    decisions = _dedupe_by(
        (d for d in state.get("decisions", []) if isinstance(d, dict) and d.get("text")),
        lambda d: _key(d.get("text")),
    )
    # A superseded decision stays only if it is still referenced; otherwise drop it.
    decisions = [d for d in decisions if str(d.get("status") or "active") != "superseded"]
    state["decisions"] = decisions[-LIMITS["decisions"]:]

    state["invariants"] = _dedupe_by(
        (i for i in state.get("invariants", []) if isinstance(i, dict) and i.get("rule")),
        lambda i: _key(i.get("rule")),
    )[-LIMITS["invariants"]:]

    state["open_work"] = _dedupe_by(
        (w for w in state.get("open_work", []) if isinstance(w, dict) and w.get("title")),
        lambda w: str(w.get("ticket_id")) if w.get("ticket_id") is not None else _key(w.get("title")),
    )[-LIMITS["open_work"]:]

    state["evidence"] = _dedupe_by(
        (e for e in state.get("evidence", []) if isinstance(e, dict) and e.get("claim")),
        lambda e: _key(e.get("claim")),
    )[-LIMITS["evidence"]:]

    for field in ("facts", "risks", "blockers"):
        notes = _dedupe_by(
            ({"text": n} for n in state.get(field, []) if _clean(n)),
            lambda n: _key(n.get("text")),
        )
        state[field] = [n["text"] for n in notes][-LIMITS[field]:]

    return state


def save_state(entity_type: str, entity_id: int | str, state: dict[str, Any]) -> str:
    from distr.core.memory.files import atomic_write_text

    normalized = normalize_state(state, entity_type, entity_id)
    normalized["schema"] = SCHEMA_VERSION
    compact_state(normalized)
    normalized["updated_at"] = _utc_now_iso()
    path = state_path(entity_type, entity_id)
    atomic_write_text(path, json.dumps(normalized, ensure_ascii=False, indent=2) + "\n")
    return str(path)


def ensure_state_file(entity_type: str, entity_id: int | str) -> str:
    path = state_path(entity_type, entity_id)
    if not path.is_file():
        return save_state(entity_type, entity_id, default_state(entity_type, entity_id))
    return str(path)


def state_digest(state: dict[str, Any]) -> str:
    """Content digest for cache keys — ignores timestamps so unchanged state hits cache."""
    payload = {
        "schema": state.get("schema", SCHEMA_VERSION),
        **{
            field: state.get(field, [])
            for field in LIST_FIELDS
        },
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Mutators — each loads, mutates, compacts, saves, and returns the new entry.
# ---------------------------------------------------------------------------


def add_decision(
    entity_type: str,
    entity_id: int | str,
    *,
    text: str,
    rationale: str = "",
    date: str | None = None,
    supersedes: str | None = None,
    status: str = "active",
) -> dict[str, Any]:
    entry = _normalize_decision(
        {
            "text": text,
            "rationale": rationale,
            "date": date or _utc_now_iso(),
            "supersedes": supersedes,
            "status": status,
        }
    )
    if not entry:
        raise ValueError("decision text is required")
    state = load_state(entity_type, entity_id)
    if supersedes:
        for decision in state["decisions"]:
            if decision.get("id") == supersedes or _key(decision.get("text")) == _key(supersedes):
                decision["status"] = "superseded"
                entry["supersedes"] = decision.get("id")
    state["decisions"] = [d for d in state["decisions"] if _key(d.get("text")) != _key(entry["text"])]
    state["decisions"].append(entry)
    save_state(entity_type, entity_id, state)
    return entry


def add_invariant(
    entity_type: str,
    entity_id: int | str,
    *,
    rule: str,
    source: str = "",
) -> dict[str, Any]:
    entry = _normalize_invariant({"rule": rule, "source": source, "created_at": _utc_now_iso()})
    if not entry:
        raise ValueError("invariant rule is required")
    state = load_state(entity_type, entity_id)
    state["invariants"] = [i for i in state["invariants"] if _key(i.get("rule")) != _key(entry["rule"])]
    state["invariants"].append(entry)
    save_state(entity_type, entity_id, state)
    return entry


def upsert_open_work(
    entity_type: str,
    entity_id: int | str,
    *,
    title: str,
    ticket_id: int | None = None,
    status: str = "in_progress",
    next_action: str = "",
    claims: Iterable[str] | None = None,
) -> dict[str, Any]:
    entry = _normalize_open_work(
        {
            "title": title,
            "ticket_id": ticket_id,
            "status": status,
            "next_action": next_action,
            "claims": list(claims or []),
            "updated_at": _utc_now_iso(),
        }
    )
    if not entry:
        raise ValueError("open work title is required")
    state = load_state(entity_type, entity_id)
    def _matches(item: dict[str, Any]) -> bool:
        if ticket_id is not None and item.get("ticket_id") == ticket_id:
            return True
        return _key(item.get("title")) == _key(title)
    state["open_work"] = [w for w in state["open_work"] if not _matches(w)]
    state["open_work"].append(entry)
    save_state(entity_type, entity_id, state)
    return entry


def record_evidence(
    entity_type: str,
    entity_id: int | str,
    *,
    claim: str,
    command: str,
    result: str,
    commit: str = "",
    artifacts: Iterable[str] | None = None,
    verified_at: str | None = None,
) -> dict[str, Any]:
    entry = _normalize_evidence(
        {
            "claim": claim,
            "command": command,
            "result": result,
            "commit": commit,
            "artifacts": list(artifacts or []),
            "verified_at": verified_at or _utc_now_iso(),
        }
    )
    if not entry:
        raise ValueError("evidence claim is required")
    state = load_state(entity_type, entity_id)
    state["evidence"] = [e for e in state["evidence"] if _key(e.get("claim")) != _key(entry["claim"])]
    state["evidence"].append(entry)
    save_state(entity_type, entity_id, state)
    return entry


def add_note(entity_type: str, entity_id: int | str, kind: str, text: str) -> list[str]:
    """Append a fact, risk or blocker. Returns the compacted list."""
    if kind not in ("facts", "risks", "blockers"):
        raise ValueError(f"unsupported note kind: {kind}")
    clean = _clean(text)
    if not clean:
        raise ValueError("note text is required")
    state = load_state(entity_type, entity_id)
    state[kind].append(clean)
    save_state(entity_type, entity_id, state)
    return list(state[kind])


# ---------------------------------------------------------------------------
# Evidence gate — a claim may only close work if passed evidence exists.
# ---------------------------------------------------------------------------


def is_claim_verified(state: dict[str, Any], claim: str) -> bool:
    target = _key(claim)
    for entry in state.get("evidence", []):
        if _key(entry.get("claim")) == target and str(entry.get("result") or "").lower() in PASSED_RESULTS:
            return True
    return False


def evidence_gate(state: dict[str, Any], required_claims: Iterable[str]) -> dict[str, Any]:
    """Check whether every required claim has passed evidence attached."""
    missing: list[str] = []
    satisfied: list[str] = []
    for claim in required_claims:
        clean = _clean(claim)
        if not clean:
            continue
        if is_claim_verified(state, clean):
            satisfied.append(clean)
        else:
            missing.append(clean)
    return {"ok": not missing, "missing": missing, "satisfied": satisfied}


_CLOSED_WORK_STATUSES = {"done", "complete", "completed", "closed", "cancelled", "canceled"}


def closure_gate(ticket_id: int | str, *, project_id: int | str | None = None) -> dict[str, Any]:
    """Enforce typed evidence for open work claims before QA/Complete moves.

    Only claims attached to active ``open_work`` items are required; tickets
    without typed claims are unaffected. Project-state claims only count when
    they are explicitly linked to this ticket.
    """
    tid = int(ticket_id)
    targets: list[tuple[str, int | str, int | None]] = [("tickets", tid, None)]
    if project_id not in (None, ""):
        targets.append(("projects", project_id, tid))
    missing: list[dict[str, Any]] = []
    satisfied: list[dict[str, Any]] = []
    for entity_type, entity_id, required_ticket in targets:
        state = load_state(entity_type, entity_id)
        for item in state.get("open_work", []):
            if not isinstance(item, dict):
                continue
            if str(item.get("status") or "").lower() in _CLOSED_WORK_STATUSES:
                continue
            if required_ticket is not None and item.get("ticket_id") != required_ticket:
                continue
            for claim in item.get("claims") or []:
                clean = _clean(claim)
                if not clean:
                    continue
                record = {
                    "entity_type": entity_type,
                    "entity_id": str(entity_id),
                    "ticket_id": tid,
                    "title": item.get("title") or "",
                    "claim": clean,
                }
                (satisfied if is_claim_verified(state, clean) else missing).append(record)
    return {"ok": not missing, "missing": missing, "satisfied": satisfied}


_NO_VALUE = {"", "none", "n/a", "na", "nil", "null", "-"}


def _delta_items(value: Any) -> list[str]:
    if value in (None, ""):
        return []
    raw = value if isinstance(value, (list, tuple, set)) else [value]
    out: list[str] = []
    for item in raw:
        clean = _clean(item)
        if clean and clean.lower() not in _NO_VALUE and clean not in out:
            out.append(clean)
    return out


def apply_memory_delta(
    entity_type: str,
    entity_id: int | str,
    delta: Any,
    *,
    passed: bool | None = None,
    source: str = "memory delta",
) -> dict[str, int]:
    """Map a structured MemoryDelta (or dict) into typed state records.

    ``passed=True`` lifts reported evidence to ``passed`` (so it satisfies the
    evidence gate); otherwise evidence is recorded as ``reported``.
    """
    data = dict(delta.to_dict()) if hasattr(delta, "to_dict") else dict(delta or {})
    counts = {"decisions": 0, "invariants": 0, "evidence": 0, "facts": 0, "risks": 0, "blockers": 0}

    for text in _delta_items(data.get("decisions")):
        add_decision(entity_type, entity_id, text=text, rationale=source)
        counts["decisions"] += 1

    for rule in _delta_items(data.get("constraints")):
        add_invariant(entity_type, entity_id, rule=rule, source=source)
        counts["invariants"] += 1

    commands = _delta_items(data.get("commands"))
    command = commands[0] if commands else ""
    result = "passed" if passed is True else ("failed" if passed is False else "reported")
    for claim in _delta_items(data.get("evidence")):
        record_evidence(entity_type, entity_id, claim=claim, command=command, result=result)
        counts["evidence"] += 1

    for field, key in (("facts", "facts"), ("risks", "risks"), ("blockers", "blockers")):
        for note in _delta_items(data.get(key)):
            state = load_state(entity_type, entity_id)
            if _key(note) in {_key(existing) for existing in state[field]}:
                continue
            add_note(entity_type, entity_id, field, note)
            counts[field] += 1

    # Lessons are recorded as facts: free-form lessons (and self-corrections)
    # are not strong enough to be invariants unless promoted deliberately.
    for lesson in _delta_items(data.get("lessons")):
        state = load_state(entity_type, entity_id)
        if _key(lesson) in {_key(existing) for existing in state["facts"]}:
            continue
        add_note(entity_type, entity_id, "facts", lesson)
        counts["facts"] += 1

    return counts


# ---------------------------------------------------------------------------
# Legacy bootstrap — seed typed state from decisions.json / ledger events.
# ---------------------------------------------------------------------------


def bootstrap_state_from_legacy(
    entity_type: str,
    entity_id: int | str,
    *,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Import user steering decisions from ledger.jsonl into typed state.

    Idempotent: existing decisions with the same text are not duplicated.
    With ``overwrite=True`` the state starts from defaults first.
    """
    state = default_state(entity_type, entity_id) if overwrite else load_state(entity_type, entity_id)
    path = companion_memory_file(entity_type, entity_id, LEDGER_FILE)  # type: ignore[arg-type]
    imported = 0
    if path.is_file():
        existing = {_key(d.get("text")) for d in state["decisions"]}
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except Exception:
                continue
            if not isinstance(event, dict) or event.get("event_type") != "user_steer":
                continue
            message = _clean(event.get("message"))
            if not message or _key(message) in existing:
                continue
            entry = _normalize_decision(
                {
                    "text": message,
                    "rationale": "imported from ledger user_steer",
                    "date": _clean(event.get("ts"), limit=40),
                }
            )
            if entry:
                state["decisions"].append(entry)
                existing.add(_key(message))
                imported += 1
    if imported or overwrite or not state_path(entity_type, entity_id).is_file():
        save_state(entity_type, entity_id, state)
        state = load_state(entity_type, entity_id)
    state["imported"] = imported  # transient, not persisted by save_state callers
    return state
