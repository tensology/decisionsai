"""Section 3 Phase 5: Prove chat edits across Pencil, Map, CutRoom, and Lepton with auth/stale/invalid guards."""
from __future__ import annotations

import copy
from pathlib import Path

import pytest

from distr.core.planning import chat_tools, open_pencil_sync


def _seed_scene(root: Path, screen_id: str, heading_id: str, heading_text: str) -> dict:
    scene = open_pencil_sync.compile_dom_to_pen_scene(
        {
            "viewport": {"width": 1280, "height": 800},
            "elements": [
                {"id": heading_id, "tag": "h1", "text": heading_text, "rect": {"x": 32, "y": 40, "w": 360, "h": 40}, "styles": {"color": "#082f49", "fontSize": "28px"}},
                {"id": "sibling-cta", "tag": "button", "role": "button", "text": "Keep me unchanged", "rect": {"x": 32, "y": 100, "w": 180, "h": 44}, "styles": {"bg": "#00adef", "color": "#ffffff"}},
            ],
        },
        screen_id=screen_id,
        label=heading_text,
        route=f"/{screen_id}",
    )
    scene["revision"] = 1
    path = root / "planning" / "scenes" / f"{screen_id}.pen"
    path.parent.mkdir(parents=True, exist_ok=True)
    open_pencil_sync._atomic_write_json(path, scene)
    return scene


def test_pencil_and_lepton_chat_heading_edit_changes_only_selected_layer_and_persists_reload(tmp_path: Path):
    for screen_id, heading_id, before_text, after_text in (
        ("orders", "orders-heading", "My Orders", "Your Order History"),
        ("lepton-shot-01", "shot-title", "Opening Reveal", "Brand Logo Reveal"),
    ):
        before = _seed_scene(tmp_path, screen_id, heading_id, before_text)
        before_sibling = copy.deepcopy(
            next(n for n in open_pencil_sync._iter_scene_nodes(before) if n.get("id") == "sibling-cta")
        )

        res = open_pencil_sync.apply_chat_scene_layer_edit(
            tmp_path,
            screen_id,
            layer_id=heading_id,
            patch={"text": after_text},
            expected_revision=1,
            tool_name="edit_scene_layer",
            authorized_tools={"edit_scene_layer", "update_wireframe"},
        )
        assert res["revision"] == 2
        assert res["edited_layer_id"] == heading_id

        # Reload from disk and verify ONLY the targeted layer changed
        reloaded = open_pencil_sync._read_pen_json(tmp_path / "planning" / "scenes" / f"{screen_id}.pen")
        nodes = {n["id"]: n for n in open_pencil_sync._iter_scene_nodes(reloaded)}
        assert nodes[heading_id]["characters"] == after_text
        assert nodes["sibling-cta"] == before_sibling


def test_chat_rejects_unauthorised_invalid_and_stale_tools_across_surfaces(tmp_path: Path):
    _seed_scene(tmp_path, "orders", "orders-heading", "My Orders")

    # Unauthorised tool rejected
    with pytest.raises(PermissionError, match="not authorised"):
        open_pencil_sync.apply_chat_scene_layer_edit(
            tmp_path,
            "orders",
            layer_id="orders-heading",
            patch={"text": "Hacked"},
            expected_revision=1,
            tool_name="delete_project",
            authorized_tools={"edit_scene_layer"},
        )

    # Invalid patch field rejected
    with pytest.raises(ValueError, match="Unsupported layer patch fields"):
        open_pencil_sync.apply_chat_scene_layer_edit(
            tmp_path,
            "orders",
            layer_id="orders-heading",
            patch={"children": []},
            expected_revision=1,
            authorized_tools={"edit_scene_layer"},
        )

    # Stale revision rejected without mutating saved file
    with pytest.raises(open_pencil_sync.SceneRevisionConflict) as exc:
        open_pencil_sync.apply_chat_scene_layer_edit(
            tmp_path,
            "orders",
            layer_id="orders-heading",
            patch={"text": "Stale edit"},
            expected_revision=99,
            authorized_tools={"edit_scene_layer"},
        )
    assert exc.value.current_revision == 1
    reloaded = open_pencil_sync._read_pen_json(tmp_path / "planning" / "scenes" / "orders.pen")
    nodes = {n["id"]: n for n in open_pencil_sync._iter_scene_nodes(reloaded)}
    assert nodes["orders-heading"]["characters"] == "My Orders"

    # Map surface: unknown/mismatched chat tool rejected
    with pytest.raises(ValueError, match="does not match"):
        chat_tools.normalise_tools([{"tool": "delete_everything", "id": 27, "item_type": "wireframe"}])

    # CutRoom surface: valid layer passes, out-of-frame layer rejected
    chat_tools._validate_cutroom_layer({"x": 10, "y": 10, "w": 40, "h": 20, "text": "Title card", "start": 0, "duration": 2.0})
    with pytest.raises(ValueError, match="extend outside the frame"):
        chat_tools._validate_cutroom_layer({"x": 80, "y": 10, "w": 40, "h": 20, "text": "Overflow"})


def test_inspector_and_chat_coexist_without_fullscreen_fixed_overlay():
    src = Path("distr/gui/web/static/development/planning/live-page-studio.js").read_text(encoding="utf-8")
    assert "position:absolute;inset:0;z-index:40" in src
    assert "position:fixed;inset:0;z-index:9000" not in src
    assert "penEditBtn?.focus?.()" in src
