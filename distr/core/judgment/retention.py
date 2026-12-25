"""Judgment corpus scale/retention/privacy/backup helpers (target: 10k records / 30 days).

Retention prunes by age (default 30 days) and max record count (default 10,000, keeping newest).
Dry-run reports counts and writes nothing; backups copy the corpus + stats under a destination.
"""

from __future__ import annotations

import gzip
import json
import re
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

TARGET_RECORDS = 10000
TARGET_DAYS = 30
_FORBIDDEN_RAW_KEYS = {"text", "prompt", "query", "document", "message", "content", "args", "body"}
_SECRET_RE = re.compile(r"(sk-[A-Za-z0-9]{10,}|ghp_[A-Za-z0-9]{10,}|AIza[0-9A-Za-z_-]{20,})")


def _parse_ts(value: Any) -> datetime | None:
    try:
        dt = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except ValueError:
        return None


def privacy_audit() -> dict[str, Any]:
    from .corpus import load_corpus

    rows = load_corpus()
    forbidden_hits: list[str] = []
    secret_hits = 0
    consent_counts: dict[str, int] = {}
    for row in rows:
        for key in row:
            if str(key).lower() in _FORBIDDEN_RAW_KEYS:
                forbidden_hits.append(f"{row.get('record_id')}:{key}")
        if _SECRET_RE.search(json.dumps(row, default=str)):
            secret_hits += 1
        consent_counts[str(row.get("consent"))] = consent_counts.get(str(row.get("consent")), 0) + 1
    return {
        "ok": not forbidden_hits and secret_hits == 0,
        "records_checked": len(rows),
        "forbidden_raw_keys": forbidden_hits[:10],
        "secret_pattern_hits": secret_hits,
        "consent": dict(sorted(consent_counts.items())),
    }


def retention_report(*, days: int = TARGET_DAYS, max_records: int = TARGET_RECORDS,
                     now: datetime | None = None) -> dict[str, Any]:
    from .corpus import corpus_path, load_corpus

    rows = load_corpus()
    now = now or datetime.now(timezone.utc)
    cutoff = now - timedelta(days=int(days))
    parsed = [(i, row, _parse_ts(row.get("created_at"))) for i, row in enumerate(rows)]
    expired = [i for i, _row, ts in parsed if ts is not None and ts < cutoff]
    expired_set = set(expired)
    remaining = [(i, row, ts) for i, row, ts in parsed if i not in expired_set]
    over_cap = max(0, len(remaining) - int(max_records))
    # keep newest max_records (by timestamp then index)
    if over_cap:
        ordered = sorted(remaining, key=lambda item: (item[2] or cutoff, item[0]))
        dropped = {i for i, _row, _ts in ordered[:over_cap]}
        keep_idx = [i for i, _row, _ts in remaining if i not in dropped]
    else:
        keep_idx = [i for i, _row, _ts in remaining]
    recent_ts = [ts for _i, _row, ts in parsed if ts is not None and ts >= cutoff]
    recent_count = len(recent_ts)
    if recent_ts:
        span_days = max(1.0, (now - min(recent_ts)).total_seconds() / 86400.0)
    else:
        span_days = 1.0
    ingest_per_day = round(recent_count / span_days, 2) if recent_count else 0.0
    projected_30d = int(round(ingest_per_day * days))
    path = corpus_path()
    size_bytes = path.stat().st_size if path.is_file() else 0
    return {
        "ok": True,
        "path": str(path),
        "records": len(rows),
        "size_bytes": size_bytes,
        "retention_days": int(days),
        "max_records": int(max_records),
        "expired": len(expired),
        "over_cap": over_cap,
        "kept": len(keep_idx),
        "would_remove": len(rows) - len(keep_idx),
        "keep_indexes": keep_idx,
        "records_last_window": recent_count,
        "ingest_per_day": ingest_per_day,
        "span_days": round(span_days, 2),
        "scale": {"target_records": TARGET_RECORDS, "target_days": TARGET_DAYS,
                  "projected_30d": projected_30d,
                  "ready_for_10k": projected_30d >= TARGET_RECORDS},
    }


def apply_retention(*, days: int = TARGET_DAYS, max_records: int = TARGET_RECORDS,
                    dry_run: bool = True, now: datetime | None = None) -> dict[str, Any]:
    from .corpus import corpus_path, load_corpus

    report = retention_report(days=days, max_records=max_records, now=now)
    keep = set(report["keep_indexes"])
    report.pop("keep_indexes", None)
    if dry_run:
        report["dry_run"] = True
        report["applied"] = False
        return report
    rows = load_corpus()
    kept = [row for i, row in enumerate(rows) if i in keep]
    path = corpus_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".jsonl.tmp")
    tmp.write_text("".join(json.dumps(r, sort_keys=True, separators=(",", ":"), default=str) + "\n"
                           for r in kept), encoding="utf-8")
    tmp.replace(path)
    report.update({"dry_run": False, "applied": True, "kept": len(kept),
                   "removed": len(rows) - len(kept)})
    return report


def backup_corpus(dest: str | Path, *, dry_run: bool = False) -> dict[str, Any]:
    from .corpus import corpus_path, corpus_stats

    src = corpus_path()
    target = Path(dest)
    if dry_run:
        return {"ok": True, "dry_run": True, "source": str(src), "out": str(target),
                "bytes": src.stat().st_size if src.is_file() else 0}
    target.parent.mkdir(parents=True, exist_ok=True)
    if src.is_file():
        with src.open("rb") as fh_in, gzip.open(target, "wb") as fh_out:
            shutil.copyfileobj(fh_in, fh_out)
    else:
        with gzip.open(target, "wt", encoding="utf-8") as fh_out:
            fh_out.write("")
    return {"ok": True, "dry_run": False, "source": str(src), "out": str(target),
            "bytes": target.stat().st_size if target.is_file() else 0,
            "stats": corpus_stats()}
