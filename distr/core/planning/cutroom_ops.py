"""Unified, diff-previewable multi-step Cutroom NLE command layer for Plan Chat and Workflows.

Provides atomic shot, layer, marker, ripple, and dead-air operations so an agent
can inspect an entire storyboard, preview a `plan_cutroom_diff(...)`, and apply
multi-step video edits cleanly without rewriting raw `.wire` documents.
"""

from __future__ import annotations

import copy
import json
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


# ---------------------------------------------------------------------------
# 16-T2 / 16-T3 / 16-T4: Overlays with stacking, Keyframes, and Captions
# ---------------------------------------------------------------------------


def upsert_overlay_layer(content: str, layer: dict[str, Any]) -> str:
    """Persist a layered video, image, or text overlay with position, size, opacity, and z_index stacking."""
    if not isinstance(layer, dict) or not str(layer.get("id") or "").strip():
        raise ValueError("Overlay layer requires a non-empty id.")
    kind = str(layer.get("kind") or "text").strip().lower()
    if kind not in {"video", "image", "text", "captions", "audio"}:
        raise ValueError(f"Unsupported overlay kind: {kind!r}")
    layers = _read_json_header(content, LAYERS_PREFIX, [])
    if not isinstance(layers, list):
        layers = []
    clean = dict(layer)
    clean["id"] = str(layer["id"]).strip()
    clean["kind"] = kind
    clean["x"] = round(max(0.0, min(100.0, float(layer.get("x", 0.0)))), 3)
    clean["y"] = round(max(0.0, min(100.0, float(layer.get("y", 0.0)))), 3)
    clean["w"] = round(max(1.0, min(100.0, float(layer.get("w", 30.0)))), 3)
    clean["h"] = round(max(1.0, min(100.0, float(layer.get("h", 20.0)))), 3)
    clean["opacity"] = round(max(0.0, min(1.0, float(layer.get("opacity", 1.0)))), 3)
    clean["z_index"] = int(layer.get("z_index", 0))
    replaced = False
    for i, existing in enumerate(layers):
        if isinstance(existing, dict) and existing.get("id") == clean["id"]:
            layers[i] = clean
            replaced = True
            break
    if not replaced:
        layers.append(clean)
    layers.sort(key=lambda item: int(item.get("z_index", 0)) if isinstance(item, dict) else 0)
    return _write_json_header(content, LAYERS_PREFIX, layers)


def _find_layer(layers: list[dict[str, Any]], layer_id: str) -> dict[str, Any]:
    for item in layers:
        if isinstance(item, dict) and str(item.get("id") or "") == str(layer_id):
            return item
    raise LookupError(f"Layer {layer_id!r} not found.")


def add_layer_keyframe(
    content: str,
    layer_id: str,
    *,
    time_s: float,
    x: float | None = None,
    y: float | None = None,
    scale: float | None = None,
    opacity: float | None = None,
) -> str:
    """Add or update a position/scale/opacity keyframe at time_s on a layer."""
    t = round(max(0.0, float(time_s)), 4)
    layers = _read_json_header(content, LAYERS_PREFIX, [])
    layer = _find_layer(layers, layer_id)
    kfs = [dict(k) for k in (layer.get("keyframes") or []) if isinstance(k, dict)]
    entry: dict[str, Any] = {"t": t}
    if x is not None:
        entry["x"] = round(float(x), 3)
    if y is not None:
        entry["y"] = round(float(y), 3)
    if scale is not None:
        entry["scale"] = round(max(0.05, float(scale)), 4)
    if opacity is not None:
        entry["opacity"] = round(max(0.0, min(1.0, float(opacity))), 4)
    kfs = [k for k in kfs if round(float(k.get("t", -1)), 4) != t]
    kfs.append(entry)
    kfs.sort(key=lambda k: float(k.get("t", 0.0)))
    layer["keyframes"] = kfs
    return _write_json_header(content, LAYERS_PREFIX, layers)


def move_layer_keyframe(content: str, layer_id: str, *, from_time_s: float, to_time_s: float) -> str:
    """Move an existing keyframe from from_time_s to to_time_s."""
    src = round(float(from_time_s), 4)
    dst = round(max(0.0, float(to_time_s)), 4)
    layers = _read_json_header(content, LAYERS_PREFIX, [])
    layer = _find_layer(layers, layer_id)
    kfs = [dict(k) for k in (layer.get("keyframes") or []) if isinstance(k, dict)]
    target = next((k for k in kfs if round(float(k.get("t", -1)), 4) == src), None)
    if target is None:
        raise LookupError(f"No keyframe at {from_time_s}s on layer {layer_id!r}.")
    target["t"] = dst
    kfs.sort(key=lambda k: float(k.get("t", 0.0)))
    layer["keyframes"] = kfs
    return _write_json_header(content, LAYERS_PREFIX, layers)


def delete_layer_keyframe(content: str, layer_id: str, *, time_s: float) -> str:
    """Delete a keyframe at time_s from a layer."""
    target_t = round(float(time_s), 4)
    layers = _read_json_header(content, LAYERS_PREFIX, [])
    layer = _find_layer(layers, layer_id)
    kfs = [dict(k) for k in (layer.get("keyframes") or []) if isinstance(k, dict)]
    kept = [k for k in kfs if round(float(k.get("t", -1)), 4) != target_t]
    if len(kept) == len(kfs):
        raise LookupError(f"No keyframe at {time_s}s on layer {layer_id!r}.")
    layer["keyframes"] = kept
    return _write_json_header(content, LAYERS_PREFIX, layers)


def interpolate_layer_keyframes(layer: dict[str, Any], time_s: float) -> dict[str, float]:
    """Linearly interpolate x, y, scale, and opacity at time_s across a layer's keyframes."""
    base = {
        "x": float(layer.get("x", 0.0)),
        "y": float(layer.get("y", 0.0)),
        "scale": float(layer.get("scale", 1.0)),
        "opacity": float(layer.get("opacity", 1.0)),
    }
    kfs = sorted(
        (k for k in (layer.get("keyframes") or []) if isinstance(k, dict) and k.get("t") is not None),
        key=lambda k: float(k["t"]),
    )
    if not kfs:
        return base
    t = float(time_s)
    result = dict(base)
    for prop in ("x", "y", "scale", "opacity"):
        pts = [(float(k["t"]), float(k[prop])) for k in kfs if k.get(prop) is not None]
        if not pts:
            continue
        if t <= pts[0][0]:
            result[prop] = round(pts[0][1], 4)
            continue
        if t >= pts[-1][0]:
            result[prop] = round(pts[-1][1], 4)
            continue
        for (t0, v0), (t1, v1) in zip(pts, pts[1:]):
            if t0 <= t <= t1:
                frac = (t - t0) / (t1 - t0) if t1 > t0 else 0.0
                result[prop] = round(v0 + (v1 - v0) * frac, 4)
                break
    return result


def _fmt_vtt_ts(seconds: float) -> str:
    ms = max(0, int(round(float(seconds) * 1000)))
    hrs, rem = divmod(ms, 3_600_000)
    mins, rem = divmod(rem, 60_000)
    secs, msec = divmod(rem, 1000)
    return f"{hrs:02d}:{mins:02d}:{secs:02d}.{msec:03d}"


def update_caption_cues_and_style(
    content: str,
    layer_id: str,
    *,
    cues: list[dict[str, Any]] | None = None,
    style: dict[str, Any] | None = None,
) -> str:
    """Persist edited caption cue timing and style on a captions layer without modifying source files."""
    layers = _read_json_header(content, LAYERS_PREFIX, [])
    layer = _find_layer(layers, layer_id)
    if cues is not None:
        clean_cues = []
        for cue in cues:
            start = max(0.0, float(cue["start"]))
            end = max(start + 0.05, float(cue["end"]))
            text = str(cue.get("text") or "").strip()
            if not text:
                raise ValueError("Caption cue text cannot be empty.")
            clean_cues.append({"start": round(start, 3), "end": round(end, 3), "text": text})
        clean_cues.sort(key=lambda c: c["start"])
        layer["cues"] = clean_cues
    if style is not None:
        clean_style = dict(layer.get("caption_style") or {})
        for k in ("font_size", "color", "bg_color", "position", "font_family"):
            if k in style and style[k] is not None:
                clean_style[k] = style[k]
        layer["caption_style"] = clean_style
    return _write_json_header(content, LAYERS_PREFIX, layers)


def render_caption_vtt(layer: dict[str, Any]) -> str:
    """Render a captions layer's cues and style into a WebVTT document."""
    lines = ["WEBVTT", ""]
    style = layer.get("caption_style") if isinstance(layer.get("caption_style"), dict) else {}
    if style:
        css_parts = []
        if style.get("color"):
            css_parts.append(f"color: {style['color']};")
        if style.get("bg_color"):
            css_parts.append(f"background-color: {style['bg_color']};")
        if style.get("font_size"):
            css_parts.append(f"font-size: {style['font_size']}px;")
        if css_parts:
            lines.extend(["STYLE", f"::cue {{ {' '.join(css_parts)} }}", ""])
    for cue in layer.get("cues") or []:
        lines.append(f"{_fmt_vtt_ts(cue['start'])} --> {_fmt_vtt_ts(cue['end'])}")
        lines.append(str(cue["text"]))
        lines.append("")
    return "\n".join(lines)
