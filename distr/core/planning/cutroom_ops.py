"""Unified, diff-previewable multi-step Cutroom NLE command layer for Plan Chat and Workflows.

Provides atomic shot, layer, marker, ripple, and dead-air operations so an agent
can inspect an entire storyboard, preview a `plan_cutroom_diff(...)`, and apply
multi-step video edits cleanly without rewriting raw `.wire` documents.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any

from distr.core.planning.cutroom_edit import ripple_voice_slot

LAYERS_PREFIX = "# decisions-board-layers: "
MARKERS_PREFIX = "# decisions-board-markers: "
DURATION_PREFIX = "# decisions-board-duration: "
FLOW_PREFIX = "# decisions-flow: "


def _read_json_header(content: str, prefix: str, default: Any) -> Any:
    for ln in str(content or "").splitlines():
        if ln.startswith(prefix):
            try:
                return copy.deepcopy(json.loads(ln[len(prefix):]))
            except Exception:
                return copy.deepcopy(default)
    return copy.deepcopy(default)


def _write_json_header(content: str, prefix: str, value: Any, *, at_end: bool = False) -> str:
    lines = str(content or "").splitlines()
    idx = next((i for i, ln in enumerate(lines) if ln.startswith(prefix)), None)
    rest = [ln for ln in lines if not ln.startswith(prefix)]
    serialized = prefix + json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    if idx is not None and idx <= len(rest):
        rest.insert(idx, serialized)
    elif at_end:
        rest.append(serialized)
    else:
        rest.insert(0, serialized)
    return "\n".join(rest).rstrip("\n") + "\n"


def _set_duration_header(content: str, total_s: float) -> str:
    lines = str(content or "").splitlines()
    idx = next((i for i, ln in enumerate(lines) if ln.startswith(DURATION_PREFIX)), None)
    val = f"{DURATION_PREFIX}{round(max(0.2, float(total_s)), 2):.2f}"
    if idx is not None:
        lines[idx] = val
    else:
        lines.insert(0, val)
    return "\n".join(lines).rstrip("\n") + "\n"


def inspect_timeline(content: str, *, project_folder: Path | None = None) -> dict[str, Any]:
    """Return a full, untruncated structured map of shots, layers, markers, and duration."""
    flow = _read_json_header(content, FLOW_PREFIX, {"nodes": {}})
    nodes = flow.get("nodes") if isinstance(flow, dict) and isinstance(flow.get("nodes"), dict) else {}
    layers = _read_json_header(content, LAYERS_PREFIX, [])
    markers = _read_json_header(content, MARKERS_PREFIX, [])
    if not isinstance(layers, list):
        layers = []
    if not isinstance(markers, list):
        markers = []

    shots: list[dict[str, Any]] = []
    for idx, (key, meta) in enumerate(nodes.items()):
        if not isinstance(meta, dict):
            continue
        s0 = float(meta.get("start_s") or 0.0)
        e0 = float(meta.get("end_s") or (s0 + 2.0))
        shots.append({
            "key": str(key),
            "order": int(meta.get("order") if meta.get("order") is not None else idx),
            "start_s": round(s0, 3),
            "end_s": round(e0, 3),
            "duration_s": round(max(0.05, e0 - s0), 3),
            "media_path": meta.get("media_path"),
            "source_start": float(meta.get("source_start") or 0.0),
            "muted": bool(meta.get("muted", False)),
            "volume": float(meta.get("volume", 1.0)),
            "note": meta.get("note") or "",
            **{k: meta[k] for k in ("start_frame", "mid_frame", "end_frame", "end_hold", "motion_class", "join_instruction") if k in meta},
        })
    shots.sort(key=lambda s: (s["order"], s["start_s"]))
    max_shot_end = max((s["end_s"] for s in shots), default=0.0)
    max_layer_end = max(
        (float(l.get("start") or 0.0) + float(l.get("duration") or 0.0) for l in layers if isinstance(l, dict)),
        default=0.0,
    )
    total_duration_s = round(max(max_shot_end, max_layer_end), 3)

    missing_media: list[str] = []
    if project_folder is not None:
        from distr.core.planning.timeline_export import _safe_media_path

        for s in shots:
            if s.get("media_path") and _safe_media_path(project_folder, s["media_path"]) is None:
                missing_media.append(str(s["media_path"]))
        for ly in layers:
            if isinstance(ly, dict) and ly.get("media_path") and _safe_media_path(project_folder, ly["media_path"]) is None:
                missing_media.append(str(ly["media_path"]))

    return {
        "shot_count": len(shots),
        "layer_count": len(layers),
        "marker_count": len(markers),
        "total_duration_s": total_duration_s,
        "shots": shots,
        "layers": layers,
        "markers": markers,
        "missing_media": sorted(set(missing_media)),
    }


def split_shot(content: str, shot_key: str, split_at_s: float) -> str:
    """Split `shot_key` at `split_at_s`, preserving media_path, audio settings, and advancing source_start."""
    flow = _read_json_header(content, FLOW_PREFIX, {"nodes": {}})
    nodes = flow.get("nodes") if isinstance(flow, dict) and isinstance(flow.get("nodes"), dict) else {}
    orig = nodes.get(shot_key)
    if not isinstance(orig, dict):
        raise ValueError(f"Shot {shot_key!r} not found.")
    s0 = float(orig.get("start_s") or 0.0)
    e0 = float(orig.get("end_s") or (s0 + 2.0))
    cut = round(float(split_at_s), 3)
    if not (s0 + 0.1 <= cut <= e0 - 0.1):
        raise ValueError(f"split_at_s ({cut}s) must lie strictly inside [{s0}s, {e0}s].")

    new_key = f"{shot_key}_b"
    suffix = 2
    while new_key in nodes:
        new_key = f"{shot_key}_b{suffix}"
        suffix += 1

    orig_src = float(orig.get("source_start") or 0.0)
    new_meta = copy.deepcopy(orig)
    new_meta["start_s"] = cut
    new_meta["end_s"] = round(e0, 3)
    if new_meta.get("media_path"):
        new_meta["source_start"] = round(max(0.0, orig_src + (cut - s0)), 3)
    if orig.get("order") is not None:
        new_meta["order"] = int(orig["order"]) + 1
        for k, v in nodes.items():
            if k != shot_key and isinstance(v, dict) and v.get("order") is not None and int(v["order"]) >= int(new_meta["order"]):
                v["order"] = int(v["order"]) + 1

    orig["end_s"] = cut
    nodes[shot_key] = orig
    nodes[new_key] = new_meta
    flow["nodes"] = nodes

    # Append a matching screen block so `.wire` stays valid alongside `# decisions-flow:`
    out = _write_json_header(content, FLOW_PREFIX, flow, at_end=True)
    if f"id={new_key}" not in out:
        lines = out.splitlines()
        flow_idx = next((i for i, ln in enumerate(lines) if ln.startswith(FLOW_PREFIX)), len(lines))
        block = [
            f'screen "{new_key} ({cut:.2f}s-{e0:.2f}s)" id={new_key} route="/shot/{new_key}"',
            f'  header "{new_key}"',
        ]
        lines = lines[:flow_idx] + block + lines[flow_idx:]
        out = "\n".join(lines).rstrip("\n") + "\n"
    return out


def trim_shot(
    content: str,
    shot_key: str,
    *,
    start_s: float | None = None,
    end_s: float | None = None,
    ripple: bool = True,
) -> str:
    """Trim a shot's start/end, advancing source_start on left-trim and optionally rippling downstream items."""
    flow = _read_json_header(content, FLOW_PREFIX, {"nodes": {}})
    nodes = flow.get("nodes") if isinstance(flow, dict) and isinstance(flow.get("nodes"), dict) else {}
    orig = nodes.get(shot_key)
    if not isinstance(orig, dict):
        raise ValueError(f"Shot {shot_key!r} not found.")
    old_start = float(orig.get("start_s") or 0.0)
    old_end = float(orig.get("end_s") or (old_start + 2.0))
    new_start = round(max(0.0, float(start_s)), 3) if start_s is not None else old_start
    new_end = round(max(new_start + 0.1, float(end_s)), 3) if end_s is not None else old_end
    if new_start != old_start and orig.get("media_path"):
        orig["source_start"] = round(max(0.0, float(orig.get("source_start") or 0.0) + (new_start - old_start)), 3)
    delta = round(new_end - old_end, 3)
    orig["start_s"] = new_start
    orig["end_s"] = new_end
    nodes[shot_key] = orig

    out = content
    if ripple and abs(delta) >= 1e-4:
        for k, v in nodes.items():
            if k == shot_key or not isinstance(v, dict):
                continue
            s_i = float(v.get("start_s") or 0.0)
            e_i = float(v.get("end_s") or (s_i + 1.0))
            if s_i >= old_end - 0.05:
                v["start_s"] = round(max(0.0, s_i + delta), 3)
                v["end_s"] = round(max(0.1, e_i + delta), 3)
        layers = _read_json_header(out, LAYERS_PREFIX, [])
        if isinstance(layers, list) and layers:
            for ly in layers:
                if isinstance(ly, dict) and float(ly.get("start") or 0.0) >= old_end - 0.05:
                    ly["start"] = round(max(0.0, float(ly.get("start") or 0.0) + delta), 3)
            out = _write_json_header(out, LAYERS_PREFIX, layers)
        markers = _read_json_header(out, MARKERS_PREFIX, [])
        if isinstance(markers, list) and markers:
            for m in markers:
                if isinstance(m, dict) and float(m.get("time") or 0.0) >= old_end - 0.05:
                    m["time"] = round(max(0.0, float(m.get("time") or 0.0) + delta), 3)
            out = _write_json_header(out, MARKERS_PREFIX, markers)

    flow["nodes"] = nodes
    out = _write_json_header(out, FLOW_PREFIX, flow, at_end=True)
    total_end = max((float(v.get("end_s") or 0.0) for v in nodes.values() if isinstance(v, dict)), default=new_end)
    return _set_duration_header(out, total_end)


def reorder_shots(content: str, ordered_keys: list[str]) -> str:
    flow = _read_json_header(content, FLOW_PREFIX, {"nodes": {}})
    nodes = flow.get("nodes") if isinstance(flow, dict) and isinstance(flow.get("nodes"), dict) else {}
    for idx, k in enumerate(ordered_keys):
        if k in nodes and isinstance(nodes[k], dict):
            nodes[k]["order"] = idx
    flow["nodes"] = nodes
    return _write_json_header(content, FLOW_PREFIX, flow, at_end=True)


def add_marker(content: str, time_s: float, title: str, *, color: str = "amber") -> str:
    markers = _read_json_header(content, MARKERS_PREFIX, [])
    if not isinstance(markers, list):
        markers = []
    t = round(max(0.0, float(time_s)), 3)
    markers.append({
        "id": f"m-{len(markers) + 1}-{int(t * 100)}",
        "type": "marker",
        "time": t,
        "title": str(title or f"Beat {len(markers) + 1}")[:60],
        "color": str(color or "amber"),
    })
    markers.sort(key=lambda m: float(m.get("time") or 0.0))
    return _write_json_header(content, MARKERS_PREFIX, markers)


def apply_cutroom_ops(
    content: str,
    ops: list[dict[str, Any]],
    *,
    project_dir: Path | None = None,
    planning_dir: Path | None = None,
) -> str:
    """Apply a multi-step list of Cutroom operations atomically to a `.wire` storyboard."""
    from distr.core.planning.chat_tools import expand_cutroom_patches

    cur = str(content or "")
    for op_spec in ops:
        if not isinstance(op_spec, dict):
            raise ValueError("Each Cutroom operation must be a JSON object.")
        op = str(op_spec.get("op") or "").strip()
        if op == "split_shot":
            cur = split_shot(cur, str(op_spec["shot_key"]), float(op_spec["split_at_s"]))
        elif op == "trim_shot":
            cur = trim_shot(
                cur,
                str(op_spec["shot_key"]),
                start_s=op_spec.get("start_s"),
                end_s=op_spec.get("end_s"),
                ripple=bool(op_spec.get("ripple", True)),
            )
        elif op == "reorder_shots":
            cur = reorder_shots(cur, list(op_spec.get("ordered_keys") or []))
        elif op == "add_marker":
            cur = add_marker(cur, float(op_spec["time_s"]), str(op_spec.get("title") or "Marker"), color=str(op_spec.get("color") or "amber"))
        elif op == "ripple_voice_slot":
            cur, _ = ripple_voice_slot(cur, str(op_spec["layer_id"]), float(op_spec["new_duration_s"]))
        else:
            # Delegate layer/step/voice/mode ops to `expand_cutroom_patches`
            expanded = expand_cutroom_patches(
                [{"tool": "patch_cutroom_layers", "id": 0, "layer_patches": [op_spec]}],
                {0: {"id": 0, "item_type": "wireframe", "content_format": "wire", "content": cur}},
                project_dir=project_dir,
                planning_dir=planning_dir,
            )
            cur = str(expanded[0]["content"])
    return cur


def plan_cutroom_diff(
    content: str,
    ops: list[dict[str, Any]],
    *,
    project_dir: Path | None = None,
    planning_dir: Path | None = None,
) -> dict[str, Any]:
    """Dry-run a multi-step Cutroom op batch and return a readable diff summary before applying."""
    before = inspect_timeline(content, project_folder=project_dir)
    next_content = apply_cutroom_ops(content, ops, project_dir=project_dir, planning_dir=planning_dir)
    after = inspect_timeline(next_content, project_folder=project_dir)
    return {
        "ok": True,
        "op_count": len(ops),
        "before_shots": before["shot_count"],
        "after_shots": after["shot_count"],
        "before_layers": before["layer_count"],
        "after_layers": after["layer_count"],
        "before_markers": before["marker_count"],
        "after_markers": after["marker_count"],
        "before_duration_s": before["total_duration_s"],
        "after_duration_s": after["total_duration_s"],
        "duration_delta_s": round(after["total_duration_s"] - before["total_duration_s"], 3),
        "next_content": next_content,
    }
