"""Codegraph-partitioned fleet planning: waves of cards with disjoint footprints."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from distr.core.fleet.leases import normalise_keys


def _card_footprint(root: Path, card: dict[str, Any]) -> dict[str, Any]:
    """Resolve a card's files/symbols from explicit fields or from the code graph."""
    files: set[str] = {str(f) for f in (card.get("files") or []) if str(f)}
    symbols: set[str] = {str(s) for s in (card.get("symbols") or []) if str(s)}
    source = "explicit"
    if not files and not symbols:
        source = "graph"
        query = " ".join(str(card.get(k) or "") for k in ("title", "description")).strip() or str(card.get("card_id") or "")
        try:
            from distr.core.codegraph.query import explore

            result = explore(root, query, limit=4) if query else {}
            for sym in result.get("resolved") or []:
                if sym.get("path"):
                    files.add(str(sym["path"]))
                if sym.get("qualified_name"):
                    symbols.add(str(sym["qualified_name"]))
            blast = result.get("blast_radius") or {}
            for path in (blast.get("by_file") or {}).keys():
                files.add(str(path))
        except Exception:
            pass
    # expand symbol leases to their file keys too
    lease_keys = normalise_keys(list(files) + [f"symbol:{s}" for s in symbols])
    return {"files": sorted(files), "symbols": sorted(symbols), "lease_keys": lease_keys, "source": source}


def partition_cards(root: str | Path, cards: list[dict[str, Any]], *, agents: int = 10) -> dict[str, Any]:
    """Assign cards to conflict-free waves via greedy graph colouring over shared footprints."""
    base = Path(root).expanduser().resolve()
    entries: list[dict[str, Any]] = []
    for index, card in enumerate(cards or []):
        if not isinstance(card, dict):
            continue
        card_id = str(card.get("card_id") or card.get("id") or f"card-{index + 1}")
        footprint = _card_footprint(base, card)
        entries.append({
            "card_id": card_id,
            "agent_id": str(card.get("agent_id") or f"agent-{index + 1}"),
            "branch": str(card.get("branch") or ""),
            "files": footprint["files"],
            "symbols": footprint["symbols"],
            "lease_keys": footprint["lease_keys"],
            "title": str(card.get("title") or ""),
            "description": str(card.get("description") or ""),
            "footprint_source": footprint["source"],
        })
    # conflict pairs: shared file or shared symbol key
    conflicts: list[dict[str, Any]] = []
    conflict_adj: dict[str, set[str]] = {e["card_id"]: set() for e in entries}
    for i in range(len(entries)):
        for j in range(i + 1, len(entries)):
            a, b = entries[i], entries[j]
            shared = sorted(set(a["files"]) & set(b["files"]))
            if not shared:
                shared_syms = sorted(set(a["symbols"]) & set(b["symbols"]))
                if shared_syms:
                    shared = [f"symbol:{s}" for s in shared_syms]
            if shared:
                conflicts.append({"a": a["card_id"], "b": b["card_id"], "shared": shared})
                conflict_adj[a["card_id"]].add(b["card_id"])
                conflict_adj[b["card_id"]].add(a["card_id"])
    # greedy colouring into waves (independent sets), capped by agents per wave
    waves: list[list[dict[str, Any]]] = []
    remaining = list(entries)
    while remaining:
        wave: list[dict[str, Any]] = []
        deferred: list[dict[str, Any]] = []
        for entry in remaining:
            if len(wave) >= max(1, int(agents)):
                deferred.append(entry)
                continue
            if any(other["card_id"] in conflict_adj[entry["card_id"]] for other in wave):
                deferred.append(entry)
                continue
            wave.append(entry)
        if not wave:  # safety: never loop forever
            wave = [remaining[0]]
            deferred = remaining[1:]
        waves.append(wave)
        remaining = deferred
    return {
        "cards": entries,
        "waves": [{"wave": index + 1, "cards": [c["card_id"] for c in wave],
                   "agents": [c["agent_id"] for c in wave]} for index, wave in enumerate(waves)],
        "wave_entries": [[c["card_id"] for c in wave] for wave in waves],
        "conflicts": conflicts,
        "max_concurrent": max((len(w) for w in waves), default=0),
        "waves_count": len(waves),
    }


def plan_waves(root: str | Path, cards: list[dict[str, Any]], *, agents: int = 10) -> dict[str, Any]:
    return partition_cards(root, cards, agents=agents)
