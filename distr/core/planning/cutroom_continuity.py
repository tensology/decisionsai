"""Shot-to-shot continuity state, Blender blocking constraints, beat enforcement, and post-gen validation.

This module is the authoritative continuity layer for Cut Room multi-shot renders.
It solves seven failure modes without altering audio, timing, or narrative:
1. Converts Blender blocking into enforceable per-shot/per-segment constraints and video slices.
2. Persists a single canonical character sheet and prop/scene state across every shot.
3. Enforces single-owner beat assignment so facial expressions and beats are never duplicated or skipped.
4. Carries state deltas (altered props, transferred energy, poses) from shot N into shot N+1.
5. Preserves camera continuity across continuous joins and detects unmotivated camera resets.
6. Enforces frame-matched joins instead of hiding mismatched motion behind crossfade transitions.
7. Excludes composited deliverables (logos, wordmarks, plates) from model generation so they are
   composited pixel-accurately in post.
"""

from __future__ import annotations

import json
import math
import re
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from distr.core.planning import cutroom_flow as flow

SHORT_TOLERANCE_S = 0.65

# Canonical facial-expression and physical-reaction families tracked for anti-duplication.
_EXPRESSION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("scream", re.compile(r"\b(?:scream(?:s|ing|ed)?|yell(?:s|ing|ed)?|shriek(?:s|ing|ed)?|roar(?:s|ing|ed)?|wide[- ]open mouth)\b", re.I)),
    ("jaw_drop", re.compile(r"\b(?:jaw[- ]?drop(?:s|ping|ped)?|gasp(?:s|ing|ed)?|agape)\b", re.I)),
    ("startled", re.compile(r"\b(?:startl(?:e|ed|ing)|jolt(?:s|ed|ing)?|flinch(?:es|ed|ing)?|jump[- ]?scare)\b", re.I)),
    ("smirk", re.compile(r"\b(?:smirk(?:s|ing|ed)?|cocky smile|sly smile)\b", re.I)),
    ("grin", re.compile(r"\b(?:grin(?:s|ning|ned)?|beam(?:s|ing|ed)?|recovered smile|big smile)\b", re.I)),
    ("shock", re.compile(r"\b(?:shock(?:ed|ing)?|wide[- ]eyed|stunned|horrified)\b", re.I)),
    ("wink", re.compile(r"\b(?:wink(?:s|ing|ed)?)\b", re.I)),
    ("frown", re.compile(r"\b(?:frown(?:s|ing|ed)?|scowl(?:s|ing|ed)?|grimace(?:s|d|ing)?)\b", re.I)),
    ("laugh", re.compile(r"\b(?:laugh(?:s|ing|ed)?|chuckle(?:s|d|ing)?|giggle(?:s|d|ing)?)\b", re.I)),
)

# Deterministic state-change patterns extracted from shot notes when explicit state_changes are omitted.
_STATE_CHANGE_PATTERNS: tuple[tuple[str, str, str, re.Pattern[str]], ...] = (
    ("orb", "shattered", "Orb shattered into shards", re.compile(r"\b(?:orb|sphere)\b.{0,40}\b(?:shatter|burst|explod|fractur|break|splinter)", re.I)),
    ("energy", "transferred_to_character", "Energy/wave transferred to character", re.compile(r"\b(?:energy|lightning|wave|ribbon|bolt|arc|surge)\b.{0,45}\b(?:transfer|hit|strike|wrap|enter|absorb|climb|flow)", re.I)),
    ("character_pose", "landed_on_stage", "Character landed on stage", re.compile(r"\b(?:land(?:s|ed|ing)?|plant(?:s|ed|ing)? feet|touch(?:es|ed)? down)\b", re.I)),
    ("character_pose", "mid_air_jump", "Character leaped into air", re.compile(r"\b(?:jump(?:s|ed|ing)?|leap(?:s|ed|ing)?|launch(?:es|ed)?|emerge(?:s|d)?)\b", re.I)),
    ("lighting", "stage_illuminated", "Stage illuminated from dark", re.compile(r"\b(?:illuminat|lit up|flood(?:s|ed)? with light|glow(?:s|ing)? bright|bloom(?:s|ed)?)\b", re.I)),
)

_LOGO_DELIVERABLE_RE = re.compile(
    r"\b(?:logo|wordmark|brand\s*mark|lockup|title\s*card|end\s*card|watermark|text\s*overlay)\b",
    re.I,
)

_STRIP_LOGO_PHRASE_RE = re.compile(
    r"(?:,\s*|\b)(?:final\s+|brand\s+|official\s+)?(?:logo|wordmark|lockup|title\s*card|end\s*card)(?:\s+(?:reveal|hold|appears?|lands?|lockup|overlay))?",
    re.I,
)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _dist3(a: list[float] | None, b: list[float] | None) -> float | None:
    if not a or not b or len(a) != 3 or len(b) != 3:
        return None
    try:
        return round(math.sqrt(sum((float(x) - float(y)) ** 2 for x, y in zip(a, b))), 4)
    except (TypeError, ValueError):
        return None


def parse_film_bible_sections(film_bible_text: str) -> dict[str, str]:
    """Parse markdown ## sections from film-bible.md without truncating Characters or Continuity."""
    sections: dict[str, str] = {}
    current = "Overview"
    buf: list[str] = []
    for raw_line in str(film_bible_text or "").splitlines():
        line = raw_line.strip()
        if line.startswith("## "):
            if buf:
                sections[current] = re.sub(r"\s+", " ", " ".join(buf)).strip()
                buf = []
            current = line[3:].strip() or "Overview"
        elif line.startswith("# "):
            continue
        elif line:
            buf.append(line)
    if buf:
        sections[current] = re.sub(r"\s+", " ", " ".join(buf)).strip()
    return {k: v for k, v in sections.items() if v}


def build_character_sheet(
    film_bible_text: str = "",
    *,
    character_sheet: dict[str, Any] | None = None,
    shots: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build a single canonical character sheet persisted across every shot and segment."""
    sections = parse_film_bible_sections(film_bible_text)
    explicit = dict(character_sheet) if isinstance(character_sheet, dict) else {}

    bible_char = sections.get("Characters") or sections.get("Character") or ""
    bible_cont = sections.get("Continuity") or ""
    name = str(explicit.get("name") or "Hero").strip()
    description = str(explicit.get("description") or bible_char).strip()
    locked_traits = [str(t).strip() for t in (explicit.get("locked_traits") or []) if str(t).strip()]

    if not locked_traits and description:
        # Extract concise clauses so face, fur/skin, wardrobe, accessories, and proportions stay locked.
        parts = [p.strip(" -•") for p in re.split(r"[.;\n]+", description) if p.strip(" -•")]
        locked_traits = parts[:6]

    ref_screens: list[str] = []
    for rk in explicit.get("reference_screens") or []:
        clean = str(rk).strip()
        if clean and clean not in ref_screens:
            ref_screens.append(clean)

    # Also pick up any explicit character_ref on shots if not already listed
    for sh in shots or []:
        for key_name in ("character_sheet_ref", "character_ref"):
            val = str(sh.get(key_name) or "").strip()
            if val and val not in ref_screens:
                ref_screens.append(val)

    return {
        "id": str(explicit.get("id") or "canonical_character"),
        "name": name,
        "description": description[:400],
        "locked_traits": locked_traits[:8],
        "continuity_rules": bible_cont[:300],
        "reference_screens": ref_screens,
        "identity_lock": True,
    }


def extract_expression_tokens(text: str) -> list[str]:
    """Extract canonical facial expression / reaction beats from a shot description."""
    raw = str(text or "")
    found: list[str] = []
    for label, pattern in _EXPRESSION_PATTERNS:
        if pattern.search(raw) and label not in found:
            found.append(label)
    return found


def extract_state_changes(shot: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract explicit or inferred state changes established by a shot."""
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()

    for item in shot.get("state_changes") or []:
        if isinstance(item, dict):
            entity = str(item.get("entity") or item.get("prop") or "scene").strip()
            state = str(item.get("state") or item.get("to") or "").strip()
            desc = str(item.get("description") or f"{entity} -> {state}").strip()
            if entity and state and (entity, state) not in seen:
                seen.add((entity, state))
                out.append({"entity": entity, "state": state, "description": desc, "source": "explicit"})

    combined = f"{shot.get('caption') or ''} {shot.get('note') or ''}"
    for entity, state, desc, pat in _STATE_CHANGE_PATTERNS:
        if pat.search(combined) and (entity, state) not in seen:
            seen.add((entity, state))
            out.append({"entity": entity, "state": state, "description": desc, "source": "inferred"})

    return out


def detect_composited_deliverables(
    shots: list[dict[str, Any]],
    *,
    closing_frame: str | None = None,
    closing_at_s: float | None = None,
    duration_s: float = 0.0,
    text_layers: list[dict[str, Any]] | None = None,
    composited_deliverables: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Collect deliverables (logos, wordmarks, plates) that must be composited in post, never generated."""
    deliverables: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for idx, raw in enumerate(composited_deliverables or []):
        if not isinstance(raw, dict):
            continue
        did = str(raw.get("id") or f"deliverable_{idx + 1}").strip()
        if did in seen_ids:
            continue
        seen_ids.add(did)
        deliverables.append({
            "id": did,
            "kind": str(raw.get("kind") or "logo").strip(),
            "label": str(raw.get("label") or raw.get("name") or did).strip(),
            "asset_path": str(raw.get("asset_path") or raw.get("path") or "").strip() or None,
            "start_s": round(max(0.0, float(raw.get("start_s") or 0.0)), 3),
            "end_s": round(max(0.0, float(raw.get("end_s") or duration_s or 0.0)), 3),
            "x": float(raw.get("x") if raw.get("x") is not None else 50.0),
            "y": float(raw.get("y") if raw.get("y") is not None else 50.0),
            "width_pct": float(raw.get("width_pct") if raw.get("width_pct") is not None else 40.0),
            "opacity": float(raw.get("opacity") if raw.get("opacity") is not None else 1.0),
            "forbid_in_generation": True,
        })

    if closing_frame and closing_at_s is not None:
        did = f"closing_plate:{closing_frame}"
        if did not in seen_ids:
            seen_ids.add(did)
            deliverables.append({
                "id": did,
                "kind": "closing_plate",
                "label": str(closing_frame),
                "asset_path": None,
                "screen_key": str(closing_frame),
                "start_s": round(max(0.0, float(closing_at_s)), 3),
                "end_s": round(max(float(closing_at_s), float(duration_s)), 3),
                "forbid_in_generation": True,
            })

    for sh in shots:
        text = f"{sh.get('caption') or ''} {sh.get('note') or ''}"
        if _LOGO_DELIVERABLE_RE.search(text):
            did = f"shot_deliverable:{sh.get('shot_key') or 'logo'}"
            if did not in seen_ids:
                seen_ids.add(did)
                deliverables.append({
                    "id": did,
                    "kind": "logo",
                    "label": str(sh.get("caption") or "Composited logo/wordmark").strip(),
                    "asset_path": str(sh.get("deliverable_asset") or "").strip() or None,
                    "start_s": round(float(sh.get("start_s") or 0.0), 3),
                    "end_s": round(float(sh.get("end_s") or duration_s or 0.0), 3),
                    "forbid_in_generation": True,
                })

    for idx, layer in enumerate(text_layers or []):
        if not isinstance(layer, dict):
            continue
        if str(layer.get("kind") or "").lower() in {"image", "logo", "text", "card"}:
            did = f"layer:{layer.get('id') or idx}"
            if did not in seen_ids:
                seen_ids.add(did)
                s0 = max(0.0, float(layer.get("start") or 0.0))
                d0 = max(0.1, float(layer.get("duration") or 2.0))
                deliverables.append({
                    "id": did,
                    "kind": str(layer.get("kind") or "overlay"),
                    "label": str(layer.get("text") or layer.get("title") or layer.get("lane") or did).strip(),
                    "asset_path": str(layer.get("media_path") or "").strip() or None,
                    "start_s": round(s0, 3),
                    "end_s": round(min(float(duration_s) if duration_s else s0 + d0, s0 + d0), 3),
                    "forbid_in_generation": True,
                })

    return deliverables


def extract_blender_constraints(
    previz_spec: dict[str, Any] | None,
    shots: list[dict[str, Any]],
    *,
    excluded_deliverables: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Convert Blender previz spec into enforceable per-shot camera, geometry, and timing constraints."""
    if not isinstance(previz_spec, dict) or not (previz_spec.get("shots") or previz_spec.get("scene_blueprint")):
        return {
            "available": False,
            "version": None,
            "fps": 24,
            "per_shot": {},
            "camera_breaks": [],
            "proxy_legend": [],
        }

    fps = int(previz_spec.get("fps") or 24)
    blueprint = previz_spec.get("scene_blueprint") or {}
    entities = blueprint.get("entities") or []
    forbid_logos = bool(excluded_deliverables)

    proxy_legend: list[dict[str, Any]] = []
    for ent in entities:
        if not isinstance(ent, dict):
            continue
        kind = str(ent.get("kind") or "").lower()
        if forbid_logos and kind in {"logo", "text_3d"}:
            continue
        proxy_legend.append({
            "name": str(ent.get("name") or kind or "Object"),
            "kind": kind,
            "color": ent.get("color"),
            "location": ent.get("location"),
            "scale": ent.get("scale"),
            "visible_from_s": ent.get("visible_from_s"),
            "visible_to_s": ent.get("visible_to_s"),
        })

    previz_by_key: dict[str, dict[str, Any]] = {}
    previz_shots = [ps for ps in (previz_spec.get("shots") or []) if isinstance(ps, dict)]
    for ps in previz_shots:
        skey = str(ps.get("shot_key") or ps.get("safe_shot_key") or "").strip()
        if skey:
            previz_by_key[skey] = ps

    per_shot: dict[str, dict[str, Any]] = {}
    camera_breaks: list[dict[str, Any]] = []
    prev_cam_end: list[float] | None = None
    prev_lens: float | None = None

    for idx, sh in enumerate(shots):
        skey = str(sh.get("shot_key") or f"shot_{idx + 1}").strip()
        ps = previz_by_key.get(skey) or (previz_shots[idx] if idx < len(previz_shots) else None)
        if not ps:
            continue

        s0 = float(ps.get("start_s") if ps.get("start_s") is not None else sh.get("start_s") or 0.0)
        e0 = float(ps.get("end_s") if ps.get("end_s") is not None else sh.get("end_s") or s0 + 1.0)
        cam_start = ps.get("cam_start")
        cam_end = ps.get("cam_end")
        target_start = ps.get("target_start")
        target_end = ps.get("target_end")
        lens_mm = float(ps.get("lens_mm") or 35.0)
        move = str(ps.get("camera_move") or "static").strip()
        target_obj = str(ps.get("target_object") or "").strip()
        if forbid_logos and target_obj.lower() in {"titlelogo", "logo"}:
            target_obj = ""

        join_type = str(sh.get("join_instruction") or ps.get("join_instruction") or "continuous").strip().lower()
        cam_jump_dist = _dist3(prev_cam_end, cam_start) if idx > 0 else 0.0
        unmotivated_jump = bool(
            idx > 0
            and join_type == "continuous"
            and cam_jump_dist is not None
            and cam_jump_dist > 0.35
        )
        if unmotivated_jump:
            camera_breaks.append({
                "shot_key": skey,
                "index": idx,
                "jump_distance": cam_jump_dist,
                "prev_cam_end": prev_cam_end,
                "cam_start": cam_start,
                "prev_lens_mm": prev_lens,
                "lens_mm": lens_mm,
            })

        active_entities: list[dict[str, Any]] = []
        for ent in proxy_legend:
            vf = ent.get("visible_from_s")
            vt = ent.get("visible_to_s")
            if vf is not None and float(vf) >= e0:
                continue
            if vt is not None and float(vt) <= s0:
                continue
            active_entities.append({
                "name": ent["name"],
                "kind": ent["kind"],
                "location": ent["location"],
                "scale": ent["scale"],
                "color": ent["color"],
            })

        obj_anims = [
            anim for anim in (ps.get("object_animations") or [])
            if isinstance(anim, dict) and not (forbid_logos and str(anim.get("object") or "").lower() in {"titlelogo", "logo"})
        ]

        per_shot[skey] = {
            "shot_key": skey,
            "start_s": round(s0, 3),
            "end_s": round(e0, 3),
            "start_frame": int(round(s0 * fps)),
            "end_frame": int(round(e0 * fps)),
            "camera_move": move,
            "lens_mm": round(lens_mm, 1),
            "target_object": target_obj,
            "cam_start": cam_start,
            "cam_end": cam_end,
            "target_start": target_start,
            "target_end": target_end,
            "join_type": join_type,
            "camera_jump_distance": cam_jump_dist,
            "unmotivated_camera_jump": unmotivated_jump,
            "active_entities": active_entities,
            "object_animations": obj_anims,
        }
        prev_cam_end = cam_end
        prev_lens = lens_mm

    return {
        "available": bool(per_shot or proxy_legend),
        "version": previz_spec.get("version"),
        "fps": fps,
        "per_shot": per_shot,
        "camera_breaks": camera_breaks,
        "proxy_legend": proxy_legend,
    }


def _nearest_audio_cue(start_s: float, end_s: float, audio_cues: list[dict[str, Any]] | None) -> float | None:
    if not audio_cues:
        return None
    best_t: float | None = None
    best_dist = 1e9
    mid = (start_s + end_s) * 0.5
    for cue in audio_cues:
        if not isinstance(cue, dict):
            continue
        t_val = cue.get("time_s")
        if t_val is None and cue.get("ms") is not None:
            t_val = float(cue["ms"]) / 1000.0
        if t_val is None:
            continue
        t = float(t_val)
        if start_s - 0.15 <= t <= end_s + 0.15:
            d = abs(t - mid)
            if d < best_dist:
                best_dist = d
                best_t = round(t, 3)
    return best_t


def build_sequence_continuity_state(
    shots: list[dict[str, Any]],
    *,
    duration_s: float,
    film_bible_text: str = "",
    setup_notes: str = "",
    previz_spec: dict[str, Any] | None = None,
    character_sheet: dict[str, Any] | None = None,
    audio_cues: list[dict[str, Any]] | None = None,
    closing_frame: str | None = None,
    closing_at_s: float | None = None,
    text_layers: list[dict[str, Any]] | None = None,
    composited_deliverables: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Assemble the canonical per-sequence continuity state carried across every shot."""
    sections = parse_film_bible_sections(film_bible_text)
    style_parts = [sections[k] for k in ("Style", "Tone", "Palette") if k in sections]
    style_summary = " | ".join(style_parts).strip()[:420]
    continuity_rules = sections.get("Continuity", "")[:320]

    char_sheet = build_character_sheet(film_bible_text, character_sheet=character_sheet, shots=shots)
    deliverables = detect_composited_deliverables(
        shots,
        closing_frame=closing_frame,
        closing_at_s=closing_at_s,
        duration_s=duration_s,
        text_layers=text_layers,
        composited_deliverables=composited_deliverables,
    )
    blender_constraints = extract_blender_constraints(
        previz_spec,
        shots,
        excluded_deliverables=deliverables,
    )

    # Track persistent world state across shots
    active_prop_states: dict[str, dict[str, Any]] = {}
    for ent in blender_constraints.get("proxy_legend") or []:
        active_prop_states[ent["name"]] = {
            "entity": ent["name"],
            "kind": ent["kind"],
            "state": "initial",
            "location": ent.get("location"),
            "scale": ent.get("scale"),
        }

    completed_beats: list[str] = []
    completed_expressions: list[str] = []
    duplicate_beats_removed: list[dict[str, Any]] = []
    beat_sheet: list[dict[str, Any]] = []
    shot_states: list[dict[str, Any]] = []

    for idx, sh in enumerate(shots):
        skey = str(sh.get("shot_key") or f"shot_{idx + 1}").strip()
        s0 = round(float(sh.get("start_s") or 0.0), 3)
        e0 = round(float(sh.get("end_s") or duration_s), 3)
        caption = str(sh.get("caption") or f"Shot {idx + 1}").strip()
        raw_note = str(sh.get("note") or "").strip()

        # Check explicit expression or inferred expressions and deduplicate adjacent repeats
        explicit_expr = str(sh.get("expression") or "").strip().lower()
        raw_exprs = ([explicit_expr] if explicit_expr else []) + [
            e for e in extract_expression_tokens(f"{caption} {raw_note}") if e != explicit_expr
        ]
        owned_exprs: list[str] = []
        for expr in raw_exprs:
            if expr in completed_expressions and not sh.get("allow_repeat_expression"):
                duplicate_beats_removed.append({
                    "shot_key": skey,
                    "expression": expr,
                    "reason": f"Expression '{expr}' was already performed in an earlier shot; removed to prevent duplicate performance.",
                })
                continue
            owned_exprs.append(expr)

        state_deltas = extract_state_changes(sh)
        cue_s = _nearest_audio_cue(s0, e0, audio_cues)
        beat_id = str(sh.get("beat_id") or f"beat_{idx + 1}_{skey}")

        incoming_snapshot = {
            "character": char_sheet["name"],
            "prop_states": {k: dict(v) for k, v in active_prop_states.items()},
            "completed_beats": list(completed_beats),
            "completed_expressions": list(completed_expressions),
        }

        # Apply state changes established by this shot to persistent world state
        for delta in state_deltas:
            active_prop_states[delta["entity"]] = {
                **active_prop_states.get(delta["entity"], {"entity": delta["entity"]}),
                "state": delta["state"],
                "description": delta["description"],
                "established_in": skey,
            }

        completed_beats.append(beat_id)
        for expr in owned_exprs:
            if expr not in completed_expressions:
                completed_expressions.append(expr)

        outgoing_snapshot = {
            "character": char_sheet["name"],
            "prop_states": {k: dict(v) for k, v in active_prop_states.items()},
            "completed_beats": list(completed_beats),
            "completed_expressions": list(completed_expressions),
        }

        # Clean note of composited logo generation directives if deliverables exist
        clean_note = raw_note
        if deliverables and _LOGO_DELIVERABLE_RE.search(clean_note):
            clean_note = _STRIP_LOGO_PHRASE_RE.sub("", clean_note).strip(" ,;-")

        beat_entry = {
            "beat_id": beat_id,
            "shot_key": skey,
            "caption": caption,
            "start_s": s0,
            "end_s": e0,
            "anchor_s": cue_s if cue_s is not None else round((s0 + e0) * 0.5, 3),
            "audio_cue_s": cue_s,
            "note": clean_note,
            "expressions": owned_exprs,
            "state_changes": state_deltas,
            "join_instruction": str(sh.get("join_instruction") or ("hard_cut" if idx == 0 else "continuous")).strip().lower(),
        }
        beat_sheet.append(beat_entry)
        shot_states.append({
            "index": idx,
            "shot_key": skey,
            "start_s": s0,
            "end_s": e0,
            "beat_id": beat_id,
            "incoming_state": incoming_snapshot,
            "outgoing_state": outgoing_snapshot,
            "active_expressions": owned_exprs,
            "state_changes": state_deltas,
            "blender_constraints": blender_constraints["per_shot"].get(skey),
            "excluded_deliverables": [
                d["id"] for d in deliverables if d["end_s"] > s0 and d["start_s"] < e0
            ],
        })

    return {
        "schema_version": 1,
        "duration_s": round(float(duration_s), 3),
        "style_locks": style_summary or str(setup_notes or "").strip()[:320],
        "continuity_rules": continuity_rules,
        "character_sheet": char_sheet,
        "blender_constraints": blender_constraints,
        "composited_deliverables": deliverables,
        "beat_sheet": beat_sheet,
        "shot_states": shot_states,
        "duplicate_beats_removed": duplicate_beats_removed,
    }


def assign_beats_to_segments(
    continuity_state: dict[str, Any],
    windows: list[tuple[float, float]],
) -> list[dict[str, Any]]:
    """Assign each beat to exactly one owner segment so boundary-crossing shots never duplicate beats."""
    beat_sheet = continuity_state.get("beat_sheet") or []
    shot_states = {s["shot_key"]: s for s in (continuity_state.get("shot_states") or [])}
    deliverables = continuity_state.get("composited_deliverables") or []
    blender_per_shot = (continuity_state.get("blender_constraints") or {}).get("per_shot") or {}

    # Determine single authoritative owner segment for every beat
    beat_owner: dict[str, int] = {}
    for beat in beat_sheet:
        anchor = float(beat["anchor_s"])
        owner = len(windows) - 1
        for seg_idx, (w0, w1) in enumerate(windows):
            if w0 - 1e-4 <= anchor < w1 - 1e-4 or (seg_idx == len(windows) - 1 and anchor <= w1 + 1e-4):
                owner = seg_idx
                break
        beat_owner[beat["beat_id"]] = owner

    out: list[dict[str, Any]] = []
    done_beats_so_far: list[str] = []
    done_exprs_so_far: list[str] = []

    for seg_idx, (w0, w1) in enumerate(windows):
        owned = [b for b in beat_sheet if beat_owner.get(b["beat_id"]) == seg_idx]
        continuing = [
            b for b in beat_sheet
            if b["end_s"] > w0 + 1e-4 and b["start_s"] < w1 - 1e-4 and beat_owner.get(b["beat_id"]) != seg_idx
        ]
        upcoming = [b for b in beat_sheet if beat_owner.get(b["beat_id"], -1) > seg_idx]

        # Incoming state comes from the first shot overlapping this segment
        first_overlap = next(
            (b for b in beat_sheet if b["end_s"] > w0 + 1e-4 and b["start_s"] < w1 - 1e-4),
            beat_sheet[-1] if beat_sheet else None,
        )
        last_overlap = next(
            (b for b in reversed(beat_sheet) if b["end_s"] > w0 + 1e-4 and b["start_s"] < w1 - 1e-4),
            first_overlap,
        )
        incoming_state = (shot_states.get(first_overlap["shot_key"]) or {}).get("incoming_state", {}) if first_overlap else {}
        outgoing_state = (shot_states.get(last_overlap["shot_key"]) or {}).get("outgoing_state", {}) if last_overlap else {}

        # Merge already-completed beats/expressions from previous segments into incoming state
        seg_completed_beats = list(dict.fromkeys([*done_beats_so_far, *(incoming_state.get("completed_beats") or [])]))
        seg_completed_exprs = list(dict.fromkeys([*done_exprs_so_far, *(incoming_state.get("completed_expressions") or [])]))

        # Collect Blender constraints for shots active in this segment
        seg_shot_keys = list(dict.fromkeys([b["shot_key"] for b in [*owned, *continuing]]))
        seg_blender = [blender_per_shot[k] for k in seg_shot_keys if k in blender_per_shot]

        seg_deliverables = [
            d for d in deliverables if d["end_s"] > w0 + 1e-4 and d["start_s"] < w1 - 1e-4
        ]
        join_type = "initial" if seg_idx == 0 else (first_overlap.get("join_instruction") if first_overlap else "continuous")

        out.append({
            "segment_index": seg_idx,
            "start_s": w0,
            "end_s": w1,
            "join_type": join_type,
            "owned_beats": owned,
            "continuing_shots": [
                {
                    "shot_key": b["shot_key"],
                    "beat_id": b["beat_id"],
                    "owner_segment": beat_owner[b["beat_id"]],
                    "role": "continuation_hold" if beat_owner[b["beat_id"]] < seg_idx else "lead_in_only",
                }
                for b in continuing
            ],
            "completed_beats_do_not_repeat": seg_completed_beats,
            "completed_expressions_do_not_repeat": seg_completed_exprs,
            "upcoming_beats_do_not_anticipate": [b["beat_id"] for b in upcoming[:4]],
            "incoming_state": incoming_state,
            "outgoing_state": outgoing_state,
            "blender_constraints": seg_blender,
            "excluded_deliverables": seg_deliverables,
        })

        for b in owned:
            if b["beat_id"] not in done_beats_so_far:
                done_beats_so_far.append(b["beat_id"])
            for ex in b.get("expressions") or []:
                if ex not in done_exprs_so_far:
                    done_exprs_so_far.append(ex)

    return out


def compile_continuity_prompt(
    segment_ctx: dict[str, Any],
    continuity_state: dict[str, Any],
    *,
    seg_index: int,
    seg_count: int,
    start_s: float,
    end_s: float,
    burn_overlays: bool = False,
    has_closing_plate: bool = False,
    max_chars: int = 2400,
) -> str:
    """Compile a deterministic, continuity-enforced segment prompt from structured state."""
    lines: list[str] = []
    if seg_index == 0:
        lines.append(
            f"Segment 1/{seg_count} ({end_s - start_s:.2f}s continuous 16:9 cinema, {start_s:.2f}s-{end_s:.2f}s)."
        )
    else:
        lines.append(
            f"Segment {seg_index + 1}/{seg_count} ({end_s - start_s:.2f}s continuous 16:9 cinema, {start_s:.2f}s-{end_s:.2f}s). "
            "Continue seamlessly from frame 1 matching exact camera position, lighting, pose, and character identity."
        )

    style_locks = continuity_state.get("style_locks") or ""
    if style_locks:
        lines.append(f"Style locks: {style_locks[:280]}")

    char_sheet = continuity_state.get("character_sheet") or {}
    if char_sheet.get("description") or char_sheet.get("locked_traits"):
        traits = "; ".join(char_sheet.get("locked_traits") or []) or char_sheet.get("description", "")
        lines.append(f"Character lock ({char_sheet.get('name', 'Hero')} - zero drift): {traits[:300]}")

    # Incoming established world/prop state
    incoming_props = (segment_ctx.get("incoming_state") or {}).get("prop_states") or {}
    altered_props = [
        f"{k}={v.get('description') or v.get('state')}"
        for k, v in incoming_props.items()
        if v.get("state") and v.get("state") != "initial"
    ]
    if altered_props:
        lines.append("Established incoming state (persist, do not reset): " + "; ".join(altered_props[:5]))

    # Enforceable Blender blocking constraints
    blender_list = segment_ctx.get("blender_constraints") or []
    if blender_list:
        cam_parts: list[str] = []
        for bc in blender_list[:4]:
            move = str(bc.get("camera_move") or "static").replace("_", " ")
            lens = int(round(float(bc.get("lens_mm") or 35)))
            targ = f" -> {bc['target_object']}" if bc.get("target_object") else ""
            coords = ""
            if bc.get("cam_start") and bc.get("cam_end"):
                coords = f" cam {bc['cam_start']}->{bc['cam_end']}"
            cam_parts.append(f"{bc['shot_key']}: {move}, {lens}mm{targ}{coords}")
        lines.append("Blender blocking lock (follow camera path & framing strictly): " + " | ".join(cam_parts))

    # Owned beats ONLY (never duplicate beats from continuing boundary shots)
    for beat in segment_ctx.get("owned_beats") or []:
        rel_s = max(0.0, float(beat["start_s"]) - start_s)
        rel_e = max(rel_s + 0.1, min(end_s, float(beat["end_s"])) - start_s)
        cue_tag = f" [audio cue {float(beat['audio_cue_s']) - start_s:.2f}s]" if beat.get("audio_cue_s") is not None else ""
        expr_tag = f" [expression once: {', '.join(beat['expressions'])}]" if beat.get("expressions") else ""
        note = str(beat.get("note") or "").strip()[:220]
        lines.append(f"{rel_s:.2f}s-{rel_e:.2f}s {beat.get('caption', 'Shot')}: {note}{cue_tag}{expr_tag}".strip())

    for cont in segment_ctx.get("continuing_shots") or []:
        if cont["role"] == "continuation_hold":
            lines.append(f"Continue motion from {cont['shot_key']} smoothly without re-performing its completed beat.")

    # Explicit anti-duplication guard
    done_exprs = segment_ctx.get("completed_expressions_do_not_repeat") or []
    if done_exprs:
        lines.append("Already performed in prior shots (DO NOT REPEAT): " + ", ".join(done_exprs))

    # Unconditional composited-deliverable exclusion rule
    has_deliverables = bool(
        continuity_state.get("composited_deliverables")
        or segment_ctx.get("excluded_deliverables")
        or burn_overlays
        or has_closing_plate
    )
    if has_deliverables:
        lines.append(
            "Do NOT generate or render any logos, wordmarks, titles, or text overlays; "
            "leave the frame clean for exact post-production compositing."
        )

    compiled = "\n".join(ln for ln in lines if ln).strip()
    return compiled[:max_chars]


def slice_previz_segment(previz_mp4: Path, out_mp4: Path, *, start_s: float, end_s: float) -> Path:
    """Slice the continuous Blender blocking MP4 to exact [start_s, end_s] for segment conditioning."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is required to slice Blender blocking video.")
    dur = max(0.2, float(end_s) - float(start_s))
    staged = out_mp4.with_suffix(".tmp.mp4")
    try:
        subprocess.run(
            [
                ffmpeg, "-y", "-v", "error",
                "-ss", f"{max(0.0, float(start_s)):.3f}",
                "-t", f"{dur:.3f}",
                "-i", str(previz_mp4),
                "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-an",
                str(staged),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=60,
        )
        staged.replace(out_mp4)
        return out_mp4
    finally:
        staged.unlink(missing_ok=True)


def _compare_boundary_frames(ref_img: np.ndarray, first_img: np.ndarray) -> dict[str, float]:
    """Compare two BGR frames for seam continuity (color histogram correlation, luma delta, MAD)."""
    a = cv2.resize(ref_img, (320, 180), interpolation=cv2.INTER_AREA)
    b = cv2.resize(first_img, (320, 180), interpolation=cv2.INTER_AREA)
    hsv_a = cv2.cvtColor(a, cv2.COLOR_BGR2HSV)
    hsv_b = cv2.cvtColor(b, cv2.COLOR_BGR2HSV)
    hist_a = cv2.calcHist([hsv_a], [0, 1], None, [24, 24], [0, 180, 0, 256])
    hist_b = cv2.calcHist([hsv_b], [0, 1], None, [24, 24], [0, 180, 0, 256])
    cv2.normalize(hist_a, hist_a)
    cv2.normalize(hist_b, hist_b)
    hist_corr = float(cv2.compareHist(hist_a, hist_b, cv2.HISTCMP_CORREL))

    gray_a = cv2.cvtColor(a, cv2.COLOR_BGR2GRAY).astype(np.float32)
    gray_b = cv2.cvtColor(b, cv2.COLOR_BGR2GRAY).astype(np.float32)
    luma_delta = float(abs(gray_a.mean() - gray_b.mean()))
    mad = float(np.abs(a.astype(np.float32) - b.astype(np.float32)).mean())

    return {
        "hist_corr": round(hist_corr, 4),
        "luma_delta": round(luma_delta, 2),
        "mad": round(mad, 2),
    }


def _measure_segment_camera_scale(frames: list[np.ndarray]) -> float | None:
    """Measure cumulative apparent camera scale across sampled frames using optical flow."""
    if len(frames) < 2:
        return None
    step = max(1, len(frames) // 8)
    sampled = frames[::step]
    if sampled[-1] is not frames[-1]:
        sampled.append(frames[-1])
    scales: list[float] = []
    for i in range(1, len(sampled)):
        sc = flow.camera_scale(sampled[i - 1], sampled[i])
        if sc is not None and 0.5 <= sc <= 2.0:
            scales.append(sc)
    if not scales:
        return None
    return round(float(math.prod(scales)), 4)


def validate_segment_continuity(
    seg_mp4: Path,
    *,
    segment_plan: dict[str, Any],
    prev_last_frame: Path | None = None,
    previz_slice_mp4: Path | None = None,
    strict: bool = True,
) -> dict[str, Any]:
    """Post-generation continuity gate that inspects a generated segment before timeline acceptance.

    Returns an inspectable evidence dictionary with `accepted` (bool), `checks`, `failures`,
    `warnings`, and `required_state`. When `accepted` is False, the caller must reject the shot
    before it enters the timeline.
    """
    failures: list[str] = []
    warnings: list[str] = []
    checks: dict[str, Any] = {}

    if not Path(seg_mp4).is_file():
        return {
            "accepted": False,
            "measured_at": _now_iso(),
            "segment_index": segment_plan.get("index"),
            "failures": ["Segment MP4 file is missing."],
            "warnings": [],
            "checks": {},
            "required_state": segment_plan.get("continuity") or {},
        }

    cap = cv2.VideoCapture(str(seg_mp4))
    frames: list[np.ndarray] = []
    fps = 0.0
    width = 0
    height = 0
    try:
        fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
        width = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH) or 0)
        height = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT) or 0)
        while len(frames) < 480:
            ok, frame = cap.read()
            if not ok:
                break
            frames.append(cv2.resize(frame, (320, 180), interpolation=cv2.INTER_AREA))
    finally:
        cap.release()

    actual_dur = (len(frames) / fps) if (fps > 0 and frames) else 0.0
    target_dur = float(segment_plan.get("duration_s") or 0.0)
    stream_ok = bool(frames and fps >= 1.0 and width > 0 and height > 0 and (actual_dur + SHORT_TOLERANCE_S >= target_dur))
    checks["stream_integrity"] = {
        "passed": stream_ok,
        "frames": len(frames),
        "fps": round(fps, 3),
        "width": width,
        "height": height,
        "actual_duration_s": round(actual_dur, 3),
        "target_duration_s": round(target_dur, 3),
    }
    if not stream_ok:
        failures.append(
            f"Stream integrity failed: decoded {len(frames)} frames ({actual_dur:.2f}s) for {target_dur:.2f}s slot."
        )

    continuity_ctx = segment_plan.get("continuity") or {}
    join_type = str(continuity_ctx.get("join_type") or "continuous").lower()

    # 2. Seam continuity check against incoming boundary frame
    if frames and prev_last_frame and Path(prev_last_frame).is_file():
        ref_img = cv2.imread(str(prev_last_frame))
        if ref_img is not None:
            metrics = _compare_boundary_frames(ref_img, frames[0])
            # Reject on continuous join only if BOTH color distribution and pixel/luma jump sharply
            seam_reset = (
                join_type == "continuous"
                and metrics["hist_corr"] < 0.20
                and metrics["mad"] > 65.0
            )
            checks["seam_continuity"] = {
                "passed": not seam_reset,
                "join_type": join_type,
                "reference_frame": Path(prev_last_frame).name,
                **metrics,
            }
            if seam_reset:
                msg = (
                    f"Seam continuity break on continuous join: hist_corr={metrics['hist_corr']}, "
                    f"mad={metrics['mad']}, luma_delta={metrics['luma_delta']}."
                )
                if strict:
                    failures.append(msg)
                else:
                    warnings.append(msg)

    # 3. Internal hard-cut and stall detection
    hard_cuts: list[int] = []
    stalls: list[int] = []
    if len(frames) >= 2:
        strengths: list[float] = [0.0]
        for i in range(1, len(frames)):
            tr = flow.transition(frames[i - 1], frames[i])
            strengths.append(tr["strength"])
            if tr["hard_cut"]:
                hard_cuts.append(i)
        for i in range(1, len(frames) - 1):
            if strengths[i] < 0.1 and min(strengths[i - 1], strengths[i + 1]) > 1.5 and (i + 1) not in hard_cuts:
                stalls.append(i)

        owned_beats = continuity_ctx.get("owned_beats") or []
        authorized_cuts = sum(1 for b in owned_beats[1:] if b.get("join_instruction") in {"cut", "hard_cut"})
        unauthorized_cuts = max(0, len(hard_cuts) - authorized_cuts)
        motion_ok = unauthorized_cuts == 0
        checks["internal_continuity"] = {
            "passed": motion_ok,
            "hard_cut_frames": hard_cuts[:16],
            "authorized_cut_count": authorized_cuts,
            "stall_frames": stalls[:16],
        }
        if not motion_ok:
            msg = f"Detected {unauthorized_cuts} unauthorized internal hard cut(s) at frames {hard_cuts[:6]}."
            if strict:
                failures.append(msg)
            else:
                warnings.append(msg)
        if stalls:
            warnings.append(f"Detected {len(stalls)} frozen/stalled frame(s) inside active motion.")

    # 4. Camera blocking alignment check (when Blender constraints or previz slice exist)
    blender_list = continuity_ctx.get("blender_constraints") or []
    measured_scale = _measure_segment_camera_scale(frames)
    previz_scale = None
    if previz_slice_mp4 and Path(previz_slice_mp4).is_file():
        pcap = cv2.VideoCapture(str(previz_slice_mp4))
        pframes: list[np.ndarray] = []
        try:
            while len(pframes) < 240:
                ok, pf = pcap.read()
                if not ok:
                    break
                pframes.append(cv2.resize(pf, (320, 180), interpolation=cv2.INTER_AREA))
        finally:
            pcap.release()
        previz_scale = _measure_segment_camera_scale(pframes)

    if blender_list or previz_scale is not None:
        primary_move = str(blender_list[0].get("camera_move") or "static") if blender_list else "unknown"
        cam_mismatch = False
        if measured_scale is not None:
            if primary_move == "push_in" and measured_scale < 0.85:
                cam_mismatch = True
            elif primary_move == "pull_out" and measured_scale > 1.18:
                cam_mismatch = True
        checks["camera_blocking"] = {
            "passed": not cam_mismatch,
            "expected_move": primary_move,
            "measured_scale": measured_scale,
            "previz_scale": previz_scale,
        }
        if cam_mismatch:
            msg = (
                f"Camera motion contradicts Blender blocking '{primary_move}' "
                f"(measured scale={measured_scale})."
            )
            if strict:
                failures.append(msg)
            else:
                warnings.append(msg)

    accepted = len(failures) == 0
    return {
        "accepted": accepted,
        "measured_at": _now_iso(),
        "segment_index": segment_plan.get("index"),
        "failures": failures,
        "warnings": warnings,
        "checks": checks,
        "required_state": {
            "join_type": join_type,
            "owned_beats": [b.get("beat_id") for b in (continuity_ctx.get("owned_beats") or [])],
            "completed_expressions_excluded": continuity_ctx.get("completed_expressions_do_not_repeat") or [],
            "excluded_deliverables": [d.get("id") for d in (continuity_ctx.get("excluded_deliverables") or [])],
            "incoming_props": list(((continuity_ctx.get("incoming_state") or {}).get("prop_states") or {}).keys()),
        },
    }
