"""Section 6: Selective evidence invalidation, event coalescing, staged removals, and transactional rollback."""
from __future__ import annotations

import copy
import hashlib
import json
from typing import Any

_VALID_EVENT_KINDS = {"route", "permission", "template", "shared_component", "asset", "content", "remove"}


def coalesce_change_events(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Coalesce duplicate change events while preserving first-seen deterministic order."""
    seen: set[tuple[str, str, str]] = set()
    out: list[dict[str, Any]] = []
    for raw in events or []:
        if not isinstance(raw, dict):
            continue
        kind = str(raw.get("kind") or "").strip().lower()
        if kind not in _VALID_EVENT_KINDS:
            raise ValueError(f"Unsupported change event kind: {kind!r}")
        screen_id = str(raw.get("screen_id") or "").strip()
        target = str(raw.get("target") or "").strip()
        key = (kind, screen_id, target)
        if key in seen:
            continue
        seen.add(key)
        out.append({"kind": kind, "screen_id": screen_id, "target": target})
    return out


def compute_invalidation_plan(
    pages: dict[str, dict[str, Any]],
    events: list[dict[str, Any]],
) -> dict[str, Any]:
    """Compute which pages need evidence invalidation, which stay intact, staged removals, and preserved manual edits."""
    coalesced = coalesce_change_events(events)
    invalidated: set[str] = set()
    staged_removals: list[str] = []
    preserved_manual: list[str] = []

    for ev in coalesced:
        kind = ev["kind"]
        sid = ev["screen_id"]
        target = ev["target"]
        if kind == "remove":
            if sid in pages and sid not in staged_removals:
                staged_removals.append(sid)
            continue
        if kind in {"route", "permission", "content"}:
            if sid in pages:
                invalidated.add(sid)
            continue
        if kind in {"template", "shared_component", "asset"} and target:
            for page_id, meta in pages.items():
                consumers = set(meta.get("shared_components") or []) | set(meta.get("templates") or []) | set(meta.get("assets") or [])
                if target in consumers:
                    invalidated.add(page_id)

    for page_id in sorted(invalidated):
        if pages[page_id].get("manual_edited"):
            preserved_manual.append(page_id)

    intact = sorted(pid for pid in pages if pid not in invalidated and pid not in staged_removals)
    return {
        "coalesced_events": coalesced,
        "invalidated": sorted(invalidated),
        "intact": intact,
        "staged_removals": sorted(staged_removals),
        "preserved_manual_edits": sorted(preserved_manual),
    }


def _snapshot_digest(snapshot: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()[:24]


def apply_refresh_with_rollback(
    state_snapshot: dict[str, Any],
    events: list[dict[str, Any]],
    *,
    cancel_at_step: int | None = None,
) -> dict[str, Any]:
    """Apply selective invalidation transactionally; cancellation rolls back to one consistent revision."""
    original = copy.deepcopy(state_snapshot)
    orig_digest = _snapshot_digest(original)
    pages = original.get("pages") if isinstance(original.get("pages"), dict) else {}
    plan = compute_invalidation_plan(pages, events)

    working = copy.deepcopy(original)
    step = 0
    for pid in plan["invalidated"]:
        step += 1
        if cancel_at_step is not None and step >= cancel_at_step:
            return {
                "status": "cancelled",
                "rolled_back": True,
                "revision": int(original.get("revision") or 1),
                "digest": orig_digest,
                "state": original,
                "plan": plan,
            }
        entry = working["pages"][pid]
        entry["evidence_valid"] = False
        if entry.get("manual_edited"):
            entry["manual_preserved"] = True
        else:
            entry["needs_recapture"] = True

    for pid in plan["staged_removals"]:
        step += 1
        if cancel_at_step is not None and step >= cancel_at_step:
            return {
                "status": "cancelled",
                "rolled_back": True,
                "revision": int(original.get("revision") or 1),
                "digest": orig_digest,
                "state": original,
                "plan": plan,
            }
        working["pages"][pid]["removal_staged"] = True

    working["revision"] = int(original.get("revision") or 1) + 1
    return {
        "status": "committed",
        "rolled_back": False,
        "revision": working["revision"],
        "digest": _snapshot_digest(working),
        "state": working,
        "plan": plan,
    }
