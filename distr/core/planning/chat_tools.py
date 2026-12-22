"""Plan chat tools (N1 item 7): typed edit ops inside the existing strict-JSON contract.

The model may tag each edit with ``"tool"``. Every op still goes through
``service.apply_agent_edits`` (workspace revision check, allowlist, validate_wireframe, the
``#|`` / decisions-flow carry, validate_flow_sidecar, validate_plan_references). Nothing here writes
directly. Undo is ``restore_revision``: the old content becomes a NEW revision (source "restore") via
``service.update_item``; undoing a create archives the item (never a row delete).
"""
from __future__ import annotations

import copy
import json
import math
import re
from pathlib import Path
from typing import Any

INTERFACE_TYPES = {"wireframe", "flows"}
ERD_TYPES = {"erd"}
DIAGRAM_TYPES = {"architecture", "diagram"}
DOCUMENT_TYPES = {"brief", "prd", "frac", "decision", "document", "file_structure"}  # handover/skills retired 2026-11-11
FAMILIES = {"interface": INTERFACE_TYPES, "erd": ERD_TYPES, "diagram": DIAGRAM_TYPES, "document": DOCUMENT_TYPES}
TOOLS = {f"{verb}_{family}": family for family in FAMILIES for verb in ("create", "update")}
AI_SOURCES = {"ai", "agent"}          # "agent" = rows written before the rename; both read as AI


def family_of(item_type: str) -> str | None:
    return next((name for name, kinds in FAMILIES.items() if item_type in kinds), None)


def expand_stencil_patches(edits: list[dict], items_by_id: dict[int, dict]) -> list[dict]:
    """Expand node-level `patch_stencil` / `insert_section` ops into full `update_interface` edits.

    Lets Plan chat and agents patch a single stencil/shot layer cleanly via `stencil_ops`
    instead of rewriting entire multi-hundred-line `.wire` documents.
    """
    from distr.core.planning.stencil_ops import insert_stencil_section, patch_stencil_node

    expanded: list[dict] = []
    for raw in edits:
        edit = dict(raw)
        tool = edit.get("tool")
        has_node_patches = isinstance(edit.get("node_patches"), list) and bool(edit.get("node_patches"))
        has_section = isinstance(edit.get("section_insert"), dict) and bool(edit.get("section_insert"))
        if tool in ("patch_stencil", "insert_section") or has_node_patches or has_section:
            item_id = edit.get("id")
            existing = items_by_id.get(int(item_id)) if item_id is not None else None
            if existing is None:
                raise ValueError(f"Stencil patch requires an existing wireframe item id (got {item_id!r}).")
            content = str(existing.get("content") or "")
            for patch in edit.pop("node_patches", None) or []:
                content = patch_stencil_node(
                    content,
                    int(patch["line"]),
                    label=patch.get("label"),
                    attrs=patch.get("attrs"),
                )
            sec = edit.pop("section_insert", None)
            if isinstance(sec, dict) and sec.get("lines"):
                content = insert_stencil_section(content, int(sec["parent_line"]), list(sec["lines"]))
            edit["content"] = content
            edit.setdefault("item_type", existing.get("item_type") or "wireframe")
            edit.setdefault("title", existing.get("title") or "Interfaces")
            edit.setdefault("content_format", existing.get("content_format") or "wire")
            edit["tool"] = "update_interface"
        expanded.append(edit)
    return expanded

LAYERS_PREFIX = "# decisions-board-layers: "
CUTROOM_LAYER_KINDS = {"text", "card", "image", "widget", "hyperframe", "blender_3d", "captions", "audio"}
CUTROOM_MUTABLE_FIELDS = {
    "name", "text", "title", "subtitle", "icon", "accent_color", "card_style", "bg_style",
    "color", "font_size", "font_weight", "font_family", "animation", "exit_animation", "anim_in_s", "anim_out_s",
    "x", "y", "w", "h", "width_pct", "rotation", "start", "duration",
    "in_offset", "source_start", "opacity", "volume", "muted", "lane",
    "stem", "fade_in", "fade_out", "position", "hidden", "html", "svg",
    "entity_kind", "blend_path", "camera_move", "lighting", "text_3d", "transparent",
    "template", "tilt_x", "tilt_y", "orbit_deg", "badge",
    "media_path", "export_media_path", "poster_path", "slug", "composition_slug",
    "canvas_width", "canvas_height", "spec_hash",
}
CUTROOM_ANIMATIONS = {"none", "fade", "slide-up", "slide-down", "slide-left", "slide-right", "pop", "zoom"}
CUTROOM_EXIT_ANIMATIONS = {"auto", *CUTROOM_ANIMATIONS}


def _is_num(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(float(value))


def _validate_cutroom_layer(layer: dict[str, Any]) -> None:
    for key in ("x", "y", "w", "h"):
        if key in layer and layer[key] is not None:
            if not _is_num(layer[key]) or not (0 <= float(layer[key]) <= 100):
                raise ValueError(f"Layer {key} must be between 0 and 100.")
    if layer.get("width_pct") is None:
        for dim, pos in (("w", "x"), ("h", "y")):
            if dim in layer and layer[dim] is not None:
                size = float(layer[dim])
                origin = float(layer.get(pos) or 0)
                if size < 8 or origin + size > 100:
                    raise ValueError("The proposed layer would extend outside the frame.")
    if "width_pct" in layer and layer["width_pct"] is not None:
        if not _is_num(layer["width_pct"]) or not (3 <= float(layer["width_pct"]) <= 100):
            raise ValueError("Layer width_pct must be between 3 and 100.")
    if "font_size" in layer and layer["font_size"] is not None:
        if not _is_num(layer["font_size"]) or not (10 <= float(layer["font_size"]) <= 120):
            raise ValueError("Layer font_size must be between 10 and 120.")
    if "rotation" in layer and layer["rotation"] is not None:
        if not _is_num(layer["rotation"]) or not (-45 <= float(layer["rotation"]) <= 45):
            raise ValueError("Layer rotation must be between -45 and 45 degrees.")
    for key in ("opacity", "volume"):
        if key in layer and layer[key] is not None:
            if not _is_num(layer[key]) or not (0 <= float(layer[key]) <= 1):
                raise ValueError(f"Layer {key} must be between 0 and 1.")
    if "start" in layer:
        if not _is_num(layer["start"]) or float(layer["start"]) < 0:
            raise ValueError("Layer start must be >= 0.")
    if "duration" in layer:
        if not _is_num(layer["duration"]) or float(layer["duration"]) < 0.05:
            raise ValueError("Layer duration must be >= 0.05s.")
    for key in ("in_offset", "source_start", "anim_in_s", "anim_out_s"):
        if key in layer and layer[key] is not None:
            if not _is_num(layer[key]) or float(layer[key]) < 0:
                raise ValueError(f"Layer {key} must be >= 0.")
    if "muted" in layer and type(layer["muted"]) is not bool:
        raise ValueError("Layer muted flag must be boolean.")
    if "text" in layer and layer["text"] is not None:
        if not isinstance(layer["text"], str) or len(layer["text"]) > 600:
            raise ValueError("Layer text must be <= 600 characters.")
    if "title" in layer and layer["title"] is not None:
        if not isinstance(layer["title"], str) or not (1 <= len(layer["title"].strip()) <= 140):
            raise ValueError("Layer title must be 1 to 140 characters.")
    if "subtitle" in layer and layer["subtitle"] is not None:
        if not isinstance(layer["subtitle"], str) or len(layer["subtitle"]) > 120:
            raise ValueError("Layer subtitle must be <= 120 characters.")
    if "animation" in layer and layer["animation"] is not None and str(layer["animation"]) not in CUTROOM_ANIMATIONS:
        raise ValueError(f"Unsupported animation {layer['animation']!r}.")
    if "exit_animation" in layer and layer["exit_animation"] is not None and str(layer["exit_animation"]) not in CUTROOM_EXIT_ANIMATIONS:
        raise ValueError(f"Unsupported exit_animation {layer['exit_animation']!r}.")
    if "card_style" in layer and layer["card_style"] is not None and str(layer["card_style"]) not in {"tile", "emblem", "row"}:
        raise ValueError(f"Unsupported card_style {layer['card_style']!r}.")
    for key in ("name", "lane", "icon", "accent_color", "color", "bg_style", "entity_kind", "camera_move", "lighting", "template", "badge", "slug", "composition_slug"):
        if key in layer and layer[key] is not None:
            if not isinstance(layer[key], str) or not (1 <= len(layer[key].strip()) <= 80):
                raise ValueError(f"Layer {key} must be 1 to 80 characters.")
    if "transparent" in layer and layer["transparent"] is not None and type(layer["transparent"]) is not bool:
        raise ValueError("Layer transparent flag must be boolean.")
    for key in ("tilt_x", "tilt_y", "orbit_deg"):
        if key in layer and layer[key] is not None:
            if not _is_num(layer[key]) or not (-60 <= float(layer[key]) <= 60):
                raise ValueError(f"Layer {key} must be between -60 and 60 degrees.")


def _validate_step_text(title: Any, body: Any) -> tuple[str, str]:
    if not isinstance(title, str) or not (1 <= len(title.strip()) <= 30):
        raise ValueError("Step title must be 1 to 30 characters.")
    if not isinstance(body, str) or not (1 <= len(body.strip()) <= 105):
        raise ValueError("Step body must be 1 to 105 characters.")
    return title.strip(), body.strip()


def _read_board_layers(content: str) -> list[dict[str, Any]]:
    for line in str(content or "").splitlines():
        if line.startswith(LAYERS_PREFIX):
            parsed = json.loads(line[len(LAYERS_PREFIX):])
            if not isinstance(parsed, list):
                raise ValueError("Invalid # decisions-board-layers JSON.")
            return copy.deepcopy(parsed)
    return []


def _write_board_layers(content: str, layers: list[dict[str, Any]]) -> str:
    lines = str(content or "").splitlines()
    idx = next((i for i, ln in enumerate(lines) if ln.startswith(LAYERS_PREFIX)), None)
    rest = [ln for ln in lines if not ln.startswith(LAYERS_PREFIX)]
    if layers:
        serialized = LAYERS_PREFIX + json.dumps(layers, ensure_ascii=False, separators=(",", ":"))
        insert_at = idx if idx is not None and idx <= len(rest) else 0
        rest.insert(insert_at, serialized)
    return "\n".join(rest).rstrip("\n") + "\n"


def _materialize_3d_layer(layer: dict[str, Any], *, project_dir: Path | None, force_blender: bool = False) -> None:
    """Scaffold 3D HyperFrame templates or render alpha Blender 3D overlays when `project_dir` is available."""
    if project_dir is None:
        return
    pdir = Path(project_dir)
    kind = str(layer.get("kind") or "").lower()
    if kind == "hyperframe":
        from distr.core.planning.cutroom_3d_templates import THREE_D_TEMPLATES, scaffold_3d_hyperframe
        import re as _re

        tpl = str(layer.get("template") or "").strip()
        if tpl not in THREE_D_TEMPLATES:
            return
        raw_slug = str(layer.get("slug") or layer.get("composition_slug") or layer.get("id") or layer.get("name") or "3d-card").lower()
        slug = _re.sub(r"[^a-z0-9-]+", "-", raw_slug).strip("-")[:48] or "3d-card"
        hf_dir = pdir / "media" / "hyperframes" / slug
        meta = scaffold_3d_hyperframe(
            hf_dir,
            template=tpl,
            title=str(layer.get("title") or layer.get("name") or "3D Showcase"),
            subtitle=str(layer.get("subtitle") or ""),
            badge=str(layer.get("badge") or ""),
            media_rel_path=str(layer.get("media_path") or ""),
            accent_color=str(layer.get("accent_color") or "#f97316"),
            duration_s=float(layer.get("duration") or 5.0),
            tilt_x=float(layer.get("tilt_x") if layer.get("tilt_x") is not None else 12.0),
            tilt_y=float(layer.get("tilt_y") if layer.get("tilt_y") is not None else -14.0),
            orbit_deg=float(layer.get("orbit_deg") if layer.get("orbit_deg") is not None else 16.0),
            width=int(layer.get("canvas_width") or 1280),
            height=int(layer.get("canvas_height") or 720),
        )
        layer["slug"] = meta["slug"]
        layer["composition_slug"] = meta["slug"]
        layer["canvas_width"] = meta["canvas_width"]
        layer["canvas_height"] = meta["canvas_height"]
    elif kind == "blender_3d":
        from distr.core.planning.blender_3d_layer import render_blender_3d_layer

        if not force_blender and layer.get("media_path") and layer.get("export_media_path"):
            return
        rendered = render_blender_3d_layer(pdir, layer, force=force_blender)
        layer["media_path"] = rendered["media_path"]
        layer["export_media_path"] = rendered["export_media_path"]
        layer["poster_path"] = rendered["poster_path"]
        layer["spec_hash"] = rendered["spec_hash"]
        layer["canvas_width"] = rendered["canvas_width"]
        layer["canvas_height"] = rendered["canvas_height"]


def expand_cutroom_patches(
    edits: list[dict],
    items_by_id: dict[int, dict],
    *,
    project_dir: Path | None = None,
    planning_dir: Path | None = None,
) -> list[dict]:
    """Expand surgical `patch_cutroom_layers` ops into `update_interface` edits."""
    expanded: list[dict] = []
    for raw in edits:
        edit = dict(raw)
        tool = edit.get("tool")
        patches = edit.get("layer_patches")
        if tool == "patch_cutroom_layers" or isinstance(patches, list):
            item_id = edit.get("id")
            existing = items_by_id.get(int(item_id)) if item_id is not None else None
            if existing is None or (existing.get("content_format") or "wire") != "wire":
                raise ValueError(f"Cutroom layer patch requires an existing storyboard wireframe id (got {item_id!r}).")
            if not isinstance(patches, list) or not (1 <= len(patches) <= 40):
                raise ValueError("layer_patches must contain 1 to 40 operations.")
            content = str(existing.get("content") or "")
            layers = _read_board_layers(content)
            for op_spec in patches:
                if not isinstance(op_spec, dict):
                    raise ValueError("Each Cutroom patch operation must be an object.")
                op = op_spec.get("op")
                if op == "update_step":
                    lid = op_spec.get("layer_id")
                    layer = next((l for l in layers if str(l.get("id")) == str(lid) and isinstance(l.get("steps"), list)), None)
                    if layer is None:
                        raise ValueError(f"HyperFrame guide layer {lid!r} not found.")
                    idx = op_spec.get("step_index")
                    steps = layer["steps"]
                    if type(idx) is not int or not (0 <= idx < len(steps)):
                        raise ValueError(f"Step index {idx!r} out of range for layer {lid!r}.")
                    cur_t, cur_title, cur_body = steps[idx]
                    raw_t = op_spec.get("time")
                    if raw_t is not None:
                        if not _is_num(raw_t) or float(raw_t) < 0:
                            raise ValueError("Step time must be >= 0.")
                        new_t = round(float(raw_t), 3)
                    else:
                        new_t = cur_t
                    raw_title = cur_title if op_spec.get("title") is None else op_spec["title"]
                    raw_body = cur_body if op_spec.get("body") is None else op_spec["body"]
                    new_title, new_body = _validate_step_text(raw_title, raw_body)
                    steps[idx] = [new_t, new_title, new_body]
                    if raw_t is not None:
                        steps.sort(key=lambda s: float(s[0]))
                elif op == "add_step":
                    lid = op_spec.get("layer_id")
                    layer = next((l for l in layers if str(l.get("id")) == str(lid) and isinstance(l.get("steps"), list)), None)
                    if layer is None:
                        raise ValueError(f"HyperFrame guide layer {lid!r} not found.")
                    raw_t = op_spec.get("time")
                    if not _is_num(raw_t) or float(raw_t) < 0:
                        raise ValueError("Added step requires time >= 0.")
                    new_title, new_body = _validate_step_text(op_spec.get("title"), op_spec.get("body"))
                    layer["steps"].append([round(float(raw_t), 3), new_title, new_body])
                    layer["steps"].sort(key=lambda s: float(s[0]))
                elif op == "remove_step":
                    lid = op_spec.get("layer_id")
                    layer = next((l for l in layers if str(l.get("id")) == str(lid) and isinstance(l.get("steps"), list)), None)
                    if layer is None:
                        raise ValueError(f"HyperFrame guide layer {lid!r} not found.")
                    idx = op_spec.get("step_index")
                    steps = layer["steps"]
                    if type(idx) is not int or not (0 <= idx < len(steps)):
                        raise ValueError(f"Step index {idx!r} out of range for layer {lid!r}.")
                    if len(steps) <= 1:
                        raise ValueError("Cannot remove the last step of a HyperFrame guide.")
                    steps.pop(idx)
                elif op == "update_layer":
                    lid = op_spec.get("layer_id")
                    layer = next((l for l in layers if str(l.get("id")) == str(lid)), None)
                    if layer is None:
                        raise ValueError(f"Timeline layer {lid!r} not found.")
                    fields = op_spec.get("fields")
                    if not isinstance(fields, dict) or not fields or set(fields) - CUTROOM_MUTABLE_FIELDS:
                        raise ValueError("update_layer requires valid mutable fields.")
                    candidate = {**layer, **fields}
                    _validate_cutroom_layer(candidate)
                    layer.update(fields)
                    if set(fields) & {"entity_kind", "blend_path", "camera_move", "lighting", "accent_color", "color", "text_3d", "transparent", "canvas_width", "canvas_height", "template", "tilt_x", "tilt_y", "orbit_deg", "title", "subtitle", "badge", "media_path", "duration"}:
                        _materialize_3d_layer(layer, project_dir=project_dir, force_blender=bool(layer.get("kind") == "blender_3d" and not fields.get("export_media_path")))
                elif op == "add_layer":
                    new_layer = op_spec.get("layer")
                    if not isinstance(new_layer, dict):
                        raise ValueError("add_layer requires a layer object.")
                    lid = str(new_layer.get("id") or "").strip()
                    kind = new_layer.get("kind")
                    if kind == "svg":
                        # Normalize legacy/LLM `kind: "svg"` into rendered `kind: "image"` with `svg` payload.
                        new_layer = {**new_layer, "kind": "image"}
                        kind = "image"
                    if not lid or any(str(l.get("id")) == lid for l in layers):
                        raise ValueError(f"add_layer requires a unique non-empty layer id (got {lid!r}).")
                    if kind not in CUTROOM_LAYER_KINDS:
                        raise ValueError(f"Unsupported layer kind {kind!r}.")
                    if "start" not in new_layer or "duration" not in new_layer:
                        raise ValueError("add_layer requires start and duration.")
                    clean_layer = copy.deepcopy(new_layer)
                    _validate_cutroom_layer(clean_layer)
                    _materialize_3d_layer(clean_layer, project_dir=project_dir, force_blender=False)
                    layers.append(clean_layer)
                elif op == "set_production_mode":
                    from distr.core.planning.stencil_ops import VALID_PRODUCTION_MODES, save_plan_setup
                    mode = str(op_spec.get("mode") or "").strip()
                    if mode not in VALID_PRODUCTION_MODES:
                        raise ValueError(f"Unsupported production_mode {mode!r}.")
                    if planning_dir is not None:
                        save_plan_setup(planning_dir, {"production_mode": mode})
                elif op == "update_voice_line":
                    lid = op_spec.get("layer_id")
                    layer = next((l for l in layers if str(l.get("id")) == str(lid) and l.get("kind") == "audio"), None)
                    if layer is None or not isinstance(layer.get("lines"), list):
                        raise ValueError(f"Voice audio layer {lid!r} with lines not found.")
                    lidx = op_spec.get("line_index")
                    if type(lidx) is not int or not (0 <= lidx < len(layer["lines"])):
                        raise ValueError(f"Voice line index {lidx!r} out of range for layer {lid!r}.")
                    new_text = str(op_spec.get("text") or "").strip()
                    if not new_text or len(new_text) > 600:
                        raise ValueError("Voice line text must be 1 to 600 characters.")
                    layer["lines"][lidx][2] = new_text
                elif op == "remove_layer":
                    lid = op_spec.get("layer_id")
                    before = len(layers)
                    layers = [l for l in layers if str(l.get("id")) != str(lid)]
                    if len(layers) == before:
                        raise ValueError(f"Timeline layer {lid!r} not found.")
                elif op in {"split_shot", "trim_shot", "reorder_shots", "add_marker", "ripple_voice_slot"}:
                    from distr.core.planning.cutroom_ops import apply_cutroom_ops

                    content = _write_board_layers(content, layers)
                    content = apply_cutroom_ops(content, [op_spec], project_dir=project_dir, planning_dir=planning_dir)
                    layers = _read_board_layers(content)
                else:
                    raise ValueError(f"Unsupported Cutroom patch operation {op!r}.")
            edit.pop("layer_patches", None)
            edit["content"] = _write_board_layers(content, layers)
            edit.setdefault("item_type", existing.get("item_type") or "wireframe")
            edit.setdefault("title", existing.get("title") or "Interfaces")
            edit.setdefault("content_format", existing.get("content_format") or "wire")
            edit["tool"] = "update_interface"
        expanded.append(edit)
    return expanded


def _find_md_heading_range(lines: list[str], heading: str) -> tuple[int, int]:
    """Return (start_idx, end_idx) for a Markdown heading section (end_idx exclusive)."""
    target = str(heading or "").strip()
    if not target:
        raise ValueError("Document patch requires a non-empty heading.")
    target_norm = re.sub(r"\s+", " ", target).lower()
    target_bare = re.sub(r"^#+\s*", "", target_norm)
    start = None
    level = 0
    for idx, line in enumerate(lines):
        m = re.match(r"^(#{1,6})\s+(.*)$", line.strip())
        if not m:
            continue
        cur_level = len(m.group(1))
        cur_full = re.sub(r"\s+", " ", line.strip()).lower()
        cur_bare = re.sub(r"\s+", " ", m.group(2).strip()).lower()
        if start is None:
            if cur_full == target_norm or cur_bare == target_bare or (target_bare.startswith("fr-") and cur_bare.startswith(target_bare)):
                start = idx
                level = cur_level
        elif cur_level <= level:
            return start, idx
    if start is None:
        raise ValueError(f"Heading {heading!r} not found in document.")
    return start, len(lines)


def apply_document_patches(content: str, patches: list[dict[str, Any]]) -> str:
    """Apply deterministic section/text patches to a Markdown planning document."""
    text = str(content or "")
    for op_spec in patches:
        if not isinstance(op_spec, dict):
            raise ValueError("Each doc_patches entry must be an object.")
        op = str(op_spec.get("op") or "").strip()
        if op == "replace_section":
            lines = text.splitlines()
            start, end = _find_md_heading_range(lines, op_spec.get("heading", ""))
            body = str(op_spec.get("content") or "").strip()
            if body.startswith("#"):
                replacement = body.splitlines()
            else:
                replacement = [lines[start], "", *body.splitlines()] if body else [lines[start]]
            lines[start:end] = replacement
            text = "\n".join(lines).rstrip() + "\n"
        elif op == "insert_after_heading":
            lines = text.splitlines()
            start, _ = _find_md_heading_range(lines, op_spec.get("heading", ""))
            addition = str(op_spec.get("content") or "").strip()
            if not addition:
                raise ValueError("insert_after_heading requires non-empty content.")
            lines[start + 1:start + 1] = ["", *addition.splitlines()]
            text = "\n".join(lines).rstrip() + "\n"
        elif op == "append_section":
            heading = str(op_spec.get("heading") or "").strip()
            body = str(op_spec.get("content") or "").strip()
            if not heading and not body:
                raise ValueError("append_section requires heading or content.")
            chunk = "\n\n".join(part for part in (heading, body) if part)
            text = (text.rstrip() + "\n\n" + chunk + "\n") if text.strip() else (chunk + "\n")
        elif op == "replace_text":
            old = op_spec.get("old")
            new = op_spec.get("new")
            if not isinstance(old, str) or not old or not isinstance(new, str):
                raise ValueError("replace_text requires non-empty string 'old' and string 'new'.")
            count = text.count(old)
            if count == 0:
                raise ValueError("replace_text target not found in document.")
            if count > 1:
                raise ValueError("replace_text target is ambiguous (matched multiple times).")
            text = text.replace(old, new, 1)
        else:
            raise ValueError(f"Unsupported document patch op {op!r}.")
    return text


def expand_document_patches(edits: list[dict], items_by_id: dict[int, dict]) -> list[dict]:
    """Expand `patch_document` / `doc_patches` ops into full `update_document` edits."""
    expanded: list[dict] = []
    for raw in edits:
        edit = dict(raw)
        tool = edit.get("tool")
        patches = edit.get("doc_patches")
        if tool == "patch_document" or (isinstance(patches, list) and patches):
            item_id = edit.get("id")
            existing = items_by_id.get(int(item_id)) if item_id is not None else None
            if existing is None:
                raise ValueError(f"Document patch requires an existing document item id (got {item_id!r}).")
            if existing.get("content_format") != "markdown":
                raise ValueError("Document patch only applies to markdown artifacts.")
            if not isinstance(patches, list) or not patches:
                raise ValueError("patch_document requires a non-empty doc_patches list.")
            edit["content"] = apply_document_patches(str(existing.get("content") or ""), patches)
            edit.pop("doc_patches", None)
            edit.setdefault("item_type", existing.get("item_type") or "document")
            edit.setdefault("title", existing.get("title") or "Document")
            edit.setdefault("content_format", "markdown")
            edit["tool"] = "update_document"
        expanded.append(edit)
    return expanded


def _split_mermaid_sidecar(content: str) -> tuple[str, str]:
    lines = str(content or "").splitlines()
    for idx in range(len(lines) - 1, -1, -1):
        if lines[idx].strip():
            if lines[idx].strip().startswith("%% decisions-flow:"):
                return "\n".join(lines[:idx]).rstrip(), lines[idx]
            break
    return "\n".join(lines).rstrip(), ""


def apply_erd_patches(content: str, patches: list[dict[str, Any]]) -> str:
    """Apply deterministic entity/field/relation patches to a Mermaid erDiagram."""
    body, sidecar = _split_mermaid_sidecar(content)
    if not body.strip():
        body = "erDiagram"
    for op_spec in patches:
        if not isinstance(op_spec, dict):
            raise ValueError("Each erd_patches entry must be an object.")
        op = str(op_spec.get("op") or "").strip()
        if op == "upsert_entity":
            entity = str(op_spec.get("entity") or "").strip()
            fields = op_spec.get("fields") or []
            if not re.fullmatch(r"[A-Za-z_][\w-]*", entity) or not isinstance(fields, list):
                raise ValueError(f"Invalid entity or fields in upsert_entity ({entity!r}).")
            block_lines = [f"    {entity} {{"] + [f"        {str(f).strip()}" for f in fields if str(f).strip()] + ["    }"]
            block = "\n".join(block_lines)
            pattern = re.compile(rf"(?m)^[ \t]*{re.escape(entity)}(?:\s*\[[^\]\n]*\])?\s*\{{[^{{}}]*\}}")
            if pattern.search(body):
                body = pattern.sub(lambda _: block, body, count=1)
            else:
                body = body.rstrip() + "\n" + block
        elif op == "add_field":
            entity = str(op_spec.get("entity") or "").strip()
            field = str(op_spec.get("field") or "").strip()
            if not re.fullmatch(r"[A-Za-z_][\w-]*", entity) or not field:
                raise ValueError("add_field requires valid entity and field.")
            pattern = re.compile(rf"(?m)^([ \t]*{re.escape(entity)}(?:\s*\[[^\]\n]*\])?\s*\{{)([^{{}}]*)(\}})")
            m = pattern.search(body)
            if not m:
                raise ValueError(f"Entity {entity!r} not found in ERD.")
            existing_lines = [ln.strip() for ln in m.group(2).splitlines() if ln.strip()]
            if field not in existing_lines:
                existing_lines.append(field)
            rebuilt = m.group(1) + "\n" + "\n".join(f"        {ln}" for ln in existing_lines) + "\n    " + m.group(3)
            body = body[:m.start()] + rebuilt + body[m.end():]
        elif op == "remove_field":
            entity = str(op_spec.get("entity") or "").strip()
            field_name = str(op_spec.get("field_name") or "").strip()
            if not re.fullmatch(r"[A-Za-z_][\w-]*", entity) or not field_name:
                raise ValueError("remove_field requires valid entity and field_name.")
            pattern = re.compile(rf"(?m)^([ \t]*{re.escape(entity)}(?:\s*\[[^\]\n]*\])?\s*\{{)([^{{}}]*)(\}})")
            m = pattern.search(body)
            if not m:
                raise ValueError(f"Entity {entity!r} not found in ERD.")
            kept = []
            removed = False
            for ln in m.group(2).splitlines():
                tokens = ln.strip().split()
                if len(tokens) >= 2 and tokens[1] == field_name:
                    removed = True
                    continue
                if ln.strip():
                    kept.append(ln.strip())
            if not removed:
                raise ValueError(f"Field {field_name!r} not found on entity {entity!r}.")
            inner = ("\n" + "\n".join(f"        {ln}" for ln in kept) + "\n    ") if kept else "\n    "
            body = body[:m.start()] + m.group(1) + inner + m.group(3) + body[m.end():]
        elif op == "upsert_relation":
            left = str(op_spec.get("left") or "").strip()
            right = str(op_spec.get("right") or "").strip()
            card = str(op_spec.get("cardinality") or "||--o{").strip()
            label = str(op_spec.get("label") or "relates_to").strip()
            if not (re.fullmatch(r"[A-Za-z_][\w-]*", left) and re.fullmatch(r"[A-Za-z_][\w-]*", right)):
                raise ValueError("upsert_relation requires valid left and right entity names.")
            rel_line = f"    {left} {card} {right} : {label}"
            rel_pat = re.compile(rf"(?m)^[ \t]*{re.escape(left)}\s+\S+\s+{re.escape(right)}\s*:.*$")
            if rel_pat.search(body):
                body = rel_pat.sub(lambda _: rel_line, body, count=1)
            else:
                body = body.rstrip() + "\n" + rel_line
        else:
            raise ValueError(f"Unsupported ERD patch op {op!r}.")
    return (body.rstrip() + "\n" + sidecar + "\n") if sidecar else (body.rstrip() + "\n")


def expand_erd_patches(edits: list[dict], items_by_id: dict[int, dict]) -> list[dict]:
    """Expand `patch_erd` / `erd_patches` ops into full `update_erd` / `update_diagram` edits."""
    expanded: list[dict] = []
    for raw in edits:
        edit = dict(raw)
        tool = edit.get("tool")
        patches = edit.get("erd_patches")
        if tool == "patch_erd" or (isinstance(patches, list) and patches):
            item_id = edit.get("id")
            existing = items_by_id.get(int(item_id)) if item_id is not None else None
            if existing is None:
                raise ValueError(f"ERD patch requires an existing mermaid item id (got {item_id!r}).")
            if existing.get("content_format") != "mermaid":
                raise ValueError("ERD patch only applies to mermaid artifacts.")
            if not isinstance(patches, list) or not patches:
                raise ValueError("patch_erd requires a non-empty erd_patches list.")
            edit["content"] = apply_erd_patches(str(existing.get("content") or ""), patches)
            edit.pop("erd_patches", None)
            item_type = existing.get("item_type") or "erd"
            edit.setdefault("item_type", item_type)
            edit.setdefault("title", existing.get("title") or "Entity relationship diagram")
            edit.setdefault("content_format", "mermaid")
            edit["tool"] = "update_erd" if item_type == "erd" else "update_diagram"
        expanded.append(edit)
    return expanded


def normalise_tools(edits: list[dict]) -> list[str]:
    """Check/derive each edit's tool name and strip the ``tool`` key (apply_agent_edits rejects it)."""
    names = []
    for edit in edits:
        family = family_of(edit.get("item_type", ""))
        derived = f"{'update' if 'id' in edit else 'create'}_{family}" if family else None
        named = edit.pop("tool", None)
        if named is not None and (named not in TOOLS or named != derived):
            raise ValueError(f"Tool {str(named)[:40]!r} does not match the edit (expected {derived}).")
        if derived is None:
            raise ValueError("This item type has no chat tool.")
        names.append(derived)
    return names


def split_dirty(edits: list[dict], names: list[str], drafts: list[dict] | None):
    """N1 Q3 default: an item with an unsaved draft in the open editor is never written by the AI.
    Returns (edits to apply, their names, conflict cards)."""
    dirty = {}
    for draft in drafts or []:
        if isinstance(draft, dict) and type(draft.get("id")) is int:
            dirty[draft["id"]] = draft.get("base_revision")
    keep, keep_names, conflicts = [], [], []
    for edit, name in zip(edits, names):
        if edit.get("id") in dirty:
            conflicts.append({"tool": name, "id": edit["id"], "item_type": edit["item_type"], "title": edit["title"],
                              "status": "conflict", "base_revision": dirty[edit["id"]],
                              "current_revision": edit.get("expected_revision"),
                              "content_format": edit["content_format"], "proposed_content": edit["content"]})
        else:
            keep.append(edit)
            keep_names.append(name)
    return keep, keep_names, conflicts


def tool_cards(names: list[str], results: list[dict], revisions: dict, conflicts: list[dict]) -> list[dict[str, Any]]:
    cards = []
    for name, result in zip(names, results):
        to_revision = int(result.get("revision_count") or result.get("revision") or 0)
        from_revision = int(revisions.get(result["id"], 0)) if name.startswith("update_") else 0
        cards.append({"tool": name, "id": result["id"], "item_type": result.get("item_type"), "title": result.get("title"),
                      "status": "applied", "from_revision": from_revision, "to_revision": to_revision,
                      "warnings": list(result.get("validation_warnings") or [])[:5]})
    return cards + conflicts


def restore_revision(workspace_id: int, item_id: int, *, revision: int, expected_revision: int) -> dict[str, Any]:
    """Undo for a tool card. revision >= 1: write that revision's content as a new revision.
    revision == 0 (undo a create): archive the item, only when the AI created it."""
    from distr.core.planning import service
    from distr.core.db.workflow import PlanItemRevision
    if type(revision) is not int or revision < 0 or type(expected_revision) is not int or expected_revision < 1:
        raise ValueError("revision and expected_revision are required.")
    if revision == 0:
        return {"archived": True, **service.archive_item(workspace_id, item_id, expected_revision=expected_revision,
                                                           allow_ai_created=True)}
    if revision >= expected_revision:
        raise ValueError("Pick an earlier revision to restore.")
    with service.get_session() as db:
        row = db.query(PlanItemRevision).filter_by(item_id=int(item_id), revision=int(revision)).one_or_none()
        if row is None:
            raise LookupError("That revision does not exist.")
        title, content = row.title, row.content
    updated = service.update_item(item_id, title=title, content=content, source="restore",
                                  instruction=f"Restored revision {revision} (undo)", expected_revision=expected_revision,
                                  workspace_id=workspace_id)
    if updated is None:
        raise LookupError("Plan item not found in this workspace.")
    return updated
