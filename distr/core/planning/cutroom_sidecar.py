"""Companion JSON sidecar for Cutroom timeline layers, markers, and transcripts.

Keeps heavy per-board Cutroom payloads (multi-KB inline SVG/widget markup,
transcript cue arrays, and 50+ layer timelines) in
`<planning_dir>/cutroom/<board_id>.cutroom.json` so `.wire` files stay compact
and never hit the 60 KB LLM edit ceiling or 200 KB item storage cap, while
remaining 100% backward-compatible with `# decisions-board-layers:` headers.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any


def sidecar_path(planning_dir: Path | str, board_id: int | str) -> Path:
    return Path(planning_dir) / "cutroom" / f"{board_id}.cutroom.json"


def read_cutroom_sidecar(planning_dir: Path | str | None, board_id: int | str | None) -> dict[str, Any]:
    if not planning_dir or board_id is None:
        return {}
    path = sidecar_path(planning_dir, board_id)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def write_cutroom_sidecar(
    planning_dir: Path | str,
    board_id: int | str,
    payload: dict[str, Any],
) -> Path:
    path = sidecar_path(planning_dir, board_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".cutroom.tmp.json")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def offload_heavy_layers(
    layers: list[dict[str, Any]],
    *,
    planning_dir: Path | str | None,
    board_id: int | str | None,
    inline_limit_bytes: int = 24_000,
) -> tuple[list[dict[str, Any]], bool]:
    """If serialized `layers` exceeds `inline_limit_bytes`, store full heavy fields in the sidecar."""
    if not planning_dir or board_id is None:
        return layers, False
    raw = json.dumps(layers, ensure_ascii=False, separators=(",", ":"))
    if len(raw.encode("utf-8")) <= inline_limit_bytes:
        return layers, False

    sidecar_blobs: dict[str, dict[str, Any]] = {}
    slim: list[dict[str, Any]] = []
    heavy_keys = ("html", "svg", "lines")
    for ly in layers:
        copy_ly = copy.deepcopy(ly)
        lid = str(copy_ly.get("id") or "")
        extracted: dict[str, Any] = {}
        for k in heavy_keys:
            val = copy_ly.get(k)
            if val and len(json.dumps(val, ensure_ascii=False)) > 512:
                extracted[k] = val
                copy_ly.pop(k, None)
        if extracted and lid:
            sidecar_blobs[lid] = extracted
            copy_ly["_sidecar_ref"] = lid
        slim.append(copy_ly)

    if sidecar_blobs:
        existing = read_cutroom_sidecar(planning_dir, board_id)
        existing["board_id"] = board_id
        existing["layer_blobs"] = sidecar_blobs
        write_cutroom_sidecar(planning_dir, board_id, existing)
        return slim, True
    return layers, False


def hydrate_layers(
    layers: list[dict[str, Any]],
    *,
    planning_dir: Path | str | None,
    board_id: int | str | None,
) -> list[dict[str, Any]]:
    """Re-attach any offloaded `html`/`svg`/`lines` fields from `.planning/cutroom/<board_id>.cutroom.json`."""
    if not planning_dir or board_id is None:
        return layers
    if not any(isinstance(ly, dict) and ly.get("_sidecar_ref") for ly in layers):
        return layers
    blobs = read_cutroom_sidecar(planning_dir, board_id).get("layer_blobs")
    if not isinstance(blobs, dict):
        return layers
    hydrated: list[dict[str, Any]] = []
    for ly in layers:
        copy_ly = copy.deepcopy(ly)
        ref = copy_ly.pop("_sidecar_ref", None)
        if ref and isinstance(blobs.get(str(ref)), dict):
            for k, v in blobs[str(ref)].items():
                copy_ly.setdefault(k, copy.deepcopy(v))
        hydrated.append(copy_ly)
    return hydrated
