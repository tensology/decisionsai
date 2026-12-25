"""Federated skill catalog: native + ECC vendor + imported/community with provenance.

Precedence is native > ECC > imported: ``load_registry`` already resolves duplicate ids
with local rows winning, ECC rows skipping ids that exist locally. This module exposes
a single uniform view with `origin`, `tier`, `hash`, `proficiency`, plus a conflict
report and the ECC routing gate (unverified ECC skills are opt-in only).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from distr.core.skills.catalog import load_registry, registry_by_id

ECC_VENDOR = {"ecc", "ecc_vendor"}
NATIVE_SOURCES = {"local", "decisionsai"}
PROFICIENCY_FILE = Path(__file__).resolve().parents[3] / "skills" / "ecc_proficiency.json"


def load_proficiency(path: Path | None = None) -> dict[str, dict[str, Any]]:
    target = Path(path) if path else PROFICIENCY_FILE
    if not target.is_file():
        return {}
    try:
        payload = json.loads(target.read_text(encoding="utf-8"))
    except Exception:
        return {}
    if not isinstance(payload, dict):
        return {}
    raw = payload.get("skills") if isinstance(payload, dict) else {}
    if isinstance(raw, list):
        return {str(e.get("id")): e for e in raw if isinstance(e, dict) and e.get("id")}
    if isinstance(raw, dict):
        return {str(k): v for k, v in raw.items() if isinstance(v, dict)}
    return {}


def origin_for(row: dict[str, Any]) -> str:
    source = str(row.get("source") or "").lower()
    if source in ECC_VENDOR:
        return "ecc"
    if source in NATIVE_SOURCES or source.endswith("_vendor") is False and str(row.get("publisher") or "") == "decisionsai":
        return "native"
    if source in {"community_vendor", "competition_vendor", "agent_reach_vendor"} or source.endswith("_vendor"):
        return "community"
    if source == "external":
        return "external"
    if row.get("source") in {"local"}:
        return "native"
    return "imported"


def proficiency_for(row: dict[str, Any], proficiency_map: dict[str, dict[str, Any]] | None = None) -> str:
    origin = origin_for(row)
    if origin == "ecc":
        entry = (proficiency_map if proficiency_map is not None else load_proficiency()).get(str(row.get("id")))
        return str((entry or {}).get("proficiency") or "untested")
    if origin == "native":
        return "verified"
    return "untested"


def federated_catalog(*, proficiency_map: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Uniform federated rows (every row carries origin/tier/hash/proficiency)."""
    rows = []
    for raw in load_registry():
        row = dict(raw)
        origin = origin_for(row)
        row["origin"] = origin
        row["proficiency"] = proficiency_for(row, proficiency_map)
        row["tier"] = str(row.get("tier") or "atomic")
        row["hash"] = str(row.get("hash") or (row.get("vendor") or {}).get("content_hash") or "")
        row["source"] = str(row.get("source") or "local")
        row["publisher"] = str(row.get("publisher") or ("decisionsai" if origin == "native" else "unknown"))
        rows.append(row)
    rows.sort(key=lambda r: str(r.get("id") or "").lower())
    return rows


def conflict_report() -> dict[str, Any]:
    """Report ids that exist in more than one upstream source (precedence native > ECC > imported)."""
    local_rows = {str(r.get("id")) for r in load_registry() if origin_for(r) == "native"}
    imported_rows = {str(r.get("id")) for r in load_registry() if origin_for(r) == "imported"}
    ecc_registry = Path.home() / ".decisions" / "harness" / "ecc-skills-registry.json"
    ecc_ids: set[str] = set()
    if ecc_registry.is_file():
        try:
            for item in json.loads(ecc_registry.read_text(encoding="utf-8")):
                if isinstance(item, dict) and item.get("id"):
                    ecc_ids.add(str(item["id"]))
        except Exception:
            ecc_ids = set()
    if not ecc_ids:
        ecc_dir = Path(__file__).resolve().parents[3] / "plugins" / "ecc" / "skills"
        if ecc_dir.is_dir():
            ecc_ids = {p.name for p in ecc_dir.iterdir() if (p / "SKILL.md").is_file()}
    return {
        "native_over_ecc": sorted(local_rows & ecc_ids),
        "native_over_imported": sorted(local_rows & imported_rows),
        "ecc_over_imported": sorted(ecc_ids & imported_rows),
        "precedence": "native > ecc > imported",
    }


def routable_ids(*, include_unverified_ecc: bool = False) -> set[str]:
    rows = federated_catalog()
    out = set()
    for row in rows:
        if row["origin"] == "ecc" and row["proficiency"] != "verified" and not include_unverified_ecc:
            continue
        out.add(str(row["id"]).lower())
    return out


def tier_counts(rows: list[dict[str, Any]] | None = None) -> dict[str, int]:
    counts: dict[str, int] = {}
    for row in rows if rows is not None else federated_catalog():
        tier = str(row.get("tier") or "atomic")
        counts[tier] = counts.get(tier, 0) + 1
    return dict(sorted(counts.items()))
