"""Reconcile fragmented Tensology calendar time entries into clean 18+ minute blocks.

Supports dry-run preview (default) and backup-before-write execution so
production Tensology entries are always backed up to db/time_ledger_backups/
before any merge or delete.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from distr.core.reports.work_blocks import GAP_SECONDS, MIN_BLOCK_SECONDS


def _parse_iso(value: str) -> datetime:
    dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def plan_tensology_merges(entries: list[dict[str, Any]], *, gap_seconds: int = GAP_SECONDS, min_seconds: int = MIN_BLOCK_SECONDS) -> list[dict[str, Any]]:
    """Group adjacent/overlapping same-project Tensology entries into clean merge groups."""
    by_proj_day: dict[tuple, list[dict[str, Any]]] = defaultdict(list)
    for row in entries or []:
        start_raw = row.get("start_at") or row.get("start")
        end_raw = row.get("end_at") or row.get("end")
        if not start_raw or not end_raw:
            continue
        start_dt = _parse_iso(start_raw)
        end_dt = _parse_iso(end_raw)
        if end_dt <= start_dt:
            continue
        pid = row.get("project_id")
        day = start_dt.date().isoformat()
        by_proj_day[(pid, day)].append({**row, "_start": start_dt, "_end": end_dt})

    merge_plans: list[dict[str, Any]] = []
    for (pid, day), group in by_proj_day.items():
        group.sort(key=lambda r: (r["_start"], r["_end"]))
        clusters: list[list[dict[str, Any]]] = []
        for item in group:
            if clusters and (item["_start"] - clusters[-1][-1]["_end"]).total_seconds() <= gap_seconds:
                clusters[-1].append(item)
            else:
                clusters.append([item])

        for cluster in clusters:
            start_dt = cluster[0]["_start"]
            end_dt = max(r["_end"] for r in cluster)
            dur = (end_dt - start_dt).total_seconds()
            needs_floor = dur < min_seconds
            if needs_floor:
                end_dt = start_dt + timedelta(seconds=min_seconds)
            if len(cluster) == 1 and not needs_floor:
                continue

            seen_titles: set[str] = set()
            titles: list[str] = []
            for r in cluster:
                t = " ".join(str(r.get("title") or r.get("description") or "").split())
                if t and t.lower() not in seen_titles:
                    seen_titles.add(t.lower())
                    titles.append(t)

            keep = cluster[0]
            drop = cluster[1:]
            merge_plans.append({
                "project_id": pid,
                "day": day,
                "keep_entry_id": keep.get("id") or keep.get("entry_id"),
                "delete_entry_ids": [r.get("id") or r.get("entry_id") for r in drop if (r.get("id") or r.get("entry_id")) is not None],
                "new_start": start_dt.isoformat(),
                "new_end": end_dt.isoformat(),
                "new_title": " | ".join(titles)[:400] or "Reconciled development work",
                "merged_count": len(cluster),
                "expanded_to_min_floor": needs_floor,
            })
    return merge_plans


def reconcile_tensology_period(start: str, end: str, *, dry_run: bool = True) -> dict[str, Any]:
    """Preview (dry_run=True) or apply (dry_run=False) Tensology calendar entry merges."""
    from distr.core.paths import DB_DIR
    from distr.core.tensology_client import configured_tensology_client

    client = configured_tensology_client()
    if client is None:
        raise RuntimeError("Tensology API client is not configured.")

    entries = client.get("time-entries", query={"start": f"{start}T00:00:00Z", "end": f"{end}T23:59:59Z"})
    if isinstance(entries, dict):
        entries = entries.get("entries") or entries.get("results") or entries.get("items") or []

    plans = plan_tensology_merges(entries)
    if dry_run:
        return {
            "success": True,
            "dry_run": True,
            "start": start,
            "end": end,
            "total_entries": len(entries),
            "merge_groups": len(plans),
            "plans": plans,
        }

    # Backup original production entries before any write.
    backup_dir = Path(DB_DIR) / "time_ledger_backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_path = backup_dir / f"tensology-calendar-backup-{stamp}.json"
    backup_path.write_text(json.dumps({"start": start, "end": end, "entries": entries}, indent=2, default=str), encoding="utf-8")

    from distr.core.tensology_client import TensologyApiError

    updated = 0
    deleted = 0
    skipped_invoiced = 0
    for plan in plans:
        keep_id = plan["keep_entry_id"]
        if keep_id is not None:
            try:
                client.patch(
                    f"time-entries/{keep_id}",
                    {
                        "title": plan["new_title"],
                        "start_at": plan["new_start"],
                        "end_at": plan["new_end"],
                        "project_id": plan["project_id"],
                    },
                    idempotency_key=f"reconcile-{stamp}-{keep_id}",
                )
                updated += 1
            except TensologyApiError as exc:
                if exc.status == 409:
                    skipped_invoiced += 1
                    continue
                raise
        for del_id in plan["delete_entry_ids"]:
            try:
                client.delete(f"time-entries/{del_id}")
                deleted += 1
            except TensologyApiError as exc:
                if exc.status == 409:
                    skipped_invoiced += 1
                    continue
                raise

    return {
        "success": True,
        "dry_run": False,
        "backup_path": str(backup_path),
        "updated": updated,
        "deleted": deleted,
        "skipped_invoiced": skipped_invoiced,
        "merge_groups": len(plans),
    }
