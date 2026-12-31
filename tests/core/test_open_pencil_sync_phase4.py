"""Phase 4 tests for DOM-to-OpenPencil Scene Sync (compiler, diff engine, endpoints, and visual context)."""
from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from distr.core.planning import dom_inspector, open_pencil_sync
from distr.gui.web.routes.development.planning import register_routes


def _make_client() -> TestClient:
    app = FastAPI()
    router = APIRouter()
    register_routes(router, templates=None)
    app.include_router(router)
    return TestClient(app)


def _sample_element_map() -> dict:
    return {
        "v": 1,
        "viewport": {"width": 1440, "height": 900},
        "source_file": "templates/invitations.html",
        "elements": [
            {
                "id": "el-header",
                "selector": "header.top-bar",
                "tag": "header",
                "role": "banner",
                "text": "",
                "rect": {"x": 0, "y": 0, "w": 1440, "h": 72},
                "styles": {
                    "display": "flex",
                    "gap": "16px",
                    "padding": "12px 24px",
                    "bg": "rgb(15, 23, 42)",
                    "radius": "0px",
                },
                "source_hint": {"file": "templates/invitations.html", "line": 4, "match_kind": "class"},
            },
            {
                "id": "el-title",
                "selector": "h1.page-title",
                "tag": "h1",
                "role": "",
                "text": "Vessel Invitations",
                "rect": {"x": 24, "y": 18, "w": 320, "h": 36},
                "styles": {
                    "fontSize": "24px",
                    "fontWeight": "700",
                    "color": "rgb(248, 250, 252)",
                },
                "source_hint": {"file": "templates/invitations.html", "line": 6, "match_kind": "text"},
            },
            {
                "id": "el-cta",
                "selector": "button.invite-cta",
                "tag": "button",
                "role": "button",
                "text": "Send Invite",
                "rect": {"x": 1240, "y": 16, "w": 176, "h": 40},
                "styles": {
                    "display": "inline-flex",
                    "padding": "8px 16px",
                    "fontSize": "14px",
                    "fontWeight": "600",
                    "color": "rgb(255, 255, 255)",
                    "bg": "rgb(37, 99, 235)",
                    "radius": "8px",
                },
                "source_hint": {"file": "templates/invitations.html", "line": 10, "match_kind": "testid"},
            },
            {
                "id": "el-main",
                "selector": "main.content",
                "tag": "main",
                "role": "main",
                "text": "",
                "rect": {"x": 0, "y": 72, "w": 1440, "h": 828},
                "styles": {
                    "display": "block",
                    "padding": "24px",
                    "bg": "rgb(255, 255, 255)",
                },
                "source_hint": {"file": "templates/invitations.html", "line": 14, "match_kind": "class"},
            },
            {
                "id": "el-hero-img",
                "selector": "img.vessel-photo",
                "tag": "img",
                "role": "",
                "text": "Vessel photo",
                "rect": {"x": 24, "y": 96, "w": 480, "h": 260},
                "styles": {
                    "radius": "12px",
                    "bg": "rgb(226, 232, 240)",
                },
                "source_hint": {"file": "templates/invitations.html", "line": 18, "match_kind": "class"},
            },
        ],
    }


def test_compile_dom_to_pen_scene_hierarchy_types_tokens_and_provenance() -> None:
    """compile_dom_to_pen_scene builds nested frames, real text/styles, design_tokens, and source_hint."""
    scene = open_pencil_sync.compile_dom_to_pen_scene(
        _sample_element_map(),
        screen_id="vessel_invitations",
        label="Vessel Invitations",
        route="/vessel-invitations",
        source_file="templates/invitations.html",
    )

    assert scene["format"] == "open-pencil-scene"
    assert scene["version"] == "1.0"
    doc = scene["document"]
    assert doc["id"] == "doc-vessel_invitations"
    assert doc["name"] == "Vessel Invitations"
    assert doc["route"] == "/vessel-invitations"
    assert doc["source_file"] == "templates/invitations.html"
    assert doc["viewport"] == {"width": 1440, "height": 900}

    pages = doc["pages"]
    assert len(pages) == 1
    root_frame = pages[0]["frames"][0]
    assert root_frame["type"] == "FRAME"
    assert root_frame["id"] == "frame-vessel_invitations"

    # Top-level children of root_frame should be header and main (nested containment!)
    top_ids = [c["id"] for c in root_frame["children"]]
    assert top_ids == ["el-header", "el-main"]

    header = root_frame["children"][0]
    assert header["type"] == "FRAME"
    assert header["layoutMode"] == "HORIZONTAL"
    assert header["itemSpacing"] == 16.0
    assert header["padding"] == {"top": 12.0, "right": 24.0, "bottom": 12.0, "left": 24.0}
    assert header["fills"] == [{"type": "SOLID", "color": "#0f172a"}]
    assert [c["id"] for c in header["children"]] == ["el-title", "el-cta"]

    title = header["children"][0]
    assert title["type"] == "TEXT"
    assert title["characters"] == "Vessel Invitations"
    assert title["fontSize"] == 24.0
    assert title["fontWeight"] == "700"
    assert title["fills"] == [{"type": "SOLID", "color": "#f8fafc"}]
    assert title["provenance"]["selector"] == "h1.page-title"
    assert title["provenance"]["source_hint"] == {
        "file": "templates/invitations.html",
        "line": 6,
        "match_kind": "text",
    }

    cta = header["children"][1]
    assert cta["type"] == "COMPONENT"
    assert cta["characters"] == "Send Invite"
    assert cta["cornerRadius"] == 8.0
    assert cta["fills"] == [{"type": "SOLID", "color": "#2563eb"}]
    assert cta["provenance"]["source_hint"]["line"] == 10

    main = root_frame["children"][1]
    assert main["type"] == "FRAME"
    assert len(main["children"]) == 1
    img = main["children"][0]
    assert img["type"] == "RECTANGLE"
    assert img["cornerRadius"] == 12.0

    # Design tokens deduplicated cleanly
    tokens = doc["design_tokens"]
    assert "#0f172a" in tokens["colors"]
    assert "#2563eb" in tokens["colors"]
    assert "14px" in tokens["font_sizes"]
    assert "24px" in tokens["font_sizes"]
    assert "16px" in tokens["spacing"]
    assert "24px" in tokens["spacing"]
    assert tokens["radii"] == ["8px", "12px"]


def test_diff_open_pencil_scenes_and_format_for_agent() -> None:
    """diff_open_pencil_scenes detects added, removed, moved/resized, text_edits, and style_edits."""
    baseline = open_pencil_sync.compile_dom_to_pen_scene(
        _sample_element_map(),
        screen_id="vessel_invitations",
        label="Vessel Invitations",
        route="/vessel-invitations",
    )
    # No changes against itself
    no_diff = open_pencil_sync.diff_open_pencil_scenes(baseline, baseline)
    assert no_diff["has_changes"] is False
    assert no_diff["total_changes"] == 0
    assert open_pencil_sync.format_scene_diff_for_agent(no_diff, screen_id="vessel_invitations") == ""

    edited = copy.deepcopy(baseline)
    root_frame = edited["document"]["pages"][0]["frames"][0]
    header = root_frame["children"][0]
    main = root_frame["children"][1]

    # 1. Text edit on title
    header["children"][0]["characters"] = "Charter Invitations"
    # 2. Move/resize + style edit on CTA button
    header["children"][1]["x"] = 1200.0
    header["children"][1]["width"] = 210.0
    header["children"][1]["cornerRadius"] = 16.0
    header["children"][1]["fills"] = [{"type": "SOLID", "color": "#16a34a"}]
    # 3. Remove image from main
    main["children"].pop(0)
    # 4. Add a new badge node inside header
    header["children"].append({
        "id": "el-badge-new",
        "name": "TEXT: Beta",
        "type": "TEXT",
        "x": 360.0,
        "y": 22.0,
        "width": 60.0,
        "height": 24.0,
        "characters": "Beta",
        "provenance": {"selector": ".beta-badge", "tag": "span", "role": "", "source_hint": {}},
    })

    diff = open_pencil_sync.diff_open_pencil_scenes(baseline, edited)
    assert diff["has_changes"] is True
    assert len(diff["added"]) == 1
    assert diff["added"][0]["id"] == "el-badge-new"
    assert diff["added"][0]["text"] == "Beta"

    assert len(diff["removed"]) == 1
    assert diff["removed"][0]["id"] == "el-hero-img"
    assert diff["removed"][0]["source_hint"]["file"] == "templates/invitations.html"

    assert len(diff["moved_or_resized"]) == 1
    assert diff["moved_or_resized"][0]["id"] == "el-cta"
    assert diff["moved_or_resized"][0]["delta"] == {"dx": -40.0, "dy": 0.0, "dw": 34.0, "dh": 0.0}

    assert len(diff["text_edits"]) == 1
    assert diff["text_edits"][0]["before"] == "Vessel Invitations"
    assert diff["text_edits"][0]["after"] == "Charter Invitations"
    assert diff["text_edits"][0]["source_hint"]["line"] == 6

    assert len(diff["style_edits"]) == 1
    assert diff["style_edits"][0]["id"] == "el-cta"
    assert "cornerRadius" in diff["style_edits"][0]["changes"]
    assert "fills" in diff["style_edits"][0]["changes"]

    assert diff["total_changes"] == 5

    brief = open_pencil_sync.format_scene_diff_for_agent(
        diff,
        screen_id="vessel_invitations",
        route="/vessel-invitations",
    )
    assert "## OpenPencil Visual Diff" in brief
    assert "route=/vessel-invitations" in brief
    assert "### Added Nodes" in brief
    assert "### Removed Nodes" in brief
    assert "### Moved / Resized" in brief
    assert "### Text Edits" in brief
    assert '"Vessel Invitations" -> "Charter Invitations"' in brief
    assert "source=templates/invitations.html:6" in brief
    assert "### Style Edits" in brief
    assert "source=templates/invitations.html:10" in brief


def test_open_pencil_scene_endpoints_round_trip_and_path_guard(tmp_path: Path) -> None:
    """Export, status, and scene-diff endpoints work end-to-end and reject path traversal."""
    planning_dir = tmp_path / "planning"
    planning_dir.mkdir(parents=True, exist_ok=True)
    (planning_dir / "invitations.elements.json").write_text(
        json.dumps(_sample_element_map()),
        encoding="utf-8",
    )

    client = _make_client()
    fake_ws = {
        "id": 7,
        "project_id": 3,
        "root_path": str(planning_dir),
        "sitemap": {
            "nodes": [
                {
                    "id": "invitations",
                    "label": "Vessel Invitations",
                    "route": "/vessel-invitations",
                    "source_file": "templates/invitations.html",
                }
            ]
        },
    }
    fake_proj = SimpleNamespace(id=3, folder_location=str(tmp_path), startup_instructions="")

    with patch("distr.core.planning.iface_shots._load", return_value=(fake_ws, fake_proj)):
        # 1. Status before export -> exists=False
        st0 = client.get("/workflows/studio/plan-workspaces/7/interface-shots/invitations/scene")
        assert st0.status_code == 200
        assert st0.json()["exists"] is False

        # 2. Export .pen scene
        exp = client.post(
            "/workflows/studio/plan-workspaces/7/interface-shots/invitations/export-scene",
            json={},
        )
        assert exp.status_code == 200
        exp_body = exp.json()
        assert exp_body["scene_path"] == "planning/scenes/invitations.pen"
        assert exp_body["baseline_path"] == "planning/scenes/invitations.baseline.pen"
        assert exp_body["node_count"] == 6  # root_frame + 5 elements
        assert exp_body["token_count"] > 0
        assert (tmp_path / "planning" / "scenes" / "invitations.pen").is_file()
        assert (tmp_path / "planning" / "scenes" / "invitations.baseline.pen").is_file()

        # 3. Status after export -> exists=True, has_unsynced_changes=False
        st1 = client.get("/workflows/studio/plan-workspaces/7/interface-shots/invitations/scene")
        assert st1.status_code == 200
        st1_body = st1.json()
        assert st1_body["exists"] is True
        assert st1_body["has_unsynced_changes"] is False
        assert st1_body["node_count"] == 6
        assert st1_body["root_frame"]["id"] == "frame-invitations"

        # 4. Diff before edits -> has_changes=False
        d0 = client.post(
            "/workflows/studio/plan-workspaces/7/interface-shots/invitations/scene-diff",
            json={},
        )
        assert d0.status_code == 200
        assert d0.json()["has_changes"] is False

        # 5. Modify the .pen file on disk (simulating user editing in OpenPencil)
        pen_file = tmp_path / "planning" / "scenes" / "invitations.pen"
        edited_doc = json.loads(pen_file.read_text(encoding="utf-8"))
        edited_doc["document"]["pages"][0]["frames"][0]["children"][0]["children"][0]["characters"] = "Fleet Invitations"
        pen_file.write_text(json.dumps(edited_doc, indent=2), encoding="utf-8")

        # 6. Status now reflects has_unsynced_changes=True
        st2 = client.get("/workflows/studio/plan-workspaces/7/interface-shots/invitations/scene")
        assert st2.status_code == 200
        assert st2.json()["has_unsynced_changes"] is True

        # 7. Diff detects the edit and produces an agent_prompt
        d1 = client.post(
            "/workflows/studio/plan-workspaces/7/interface-shots/invitations/scene-diff",
            json={},
        )
        assert d1.status_code == 200
        d1_body = d1.json()
        assert d1_body["has_changes"] is True
        assert d1_body["total_changes"] == 1
        assert "Fleet Invitations" in d1_body["agent_prompt"]
        assert "templates/invitations.html:6" in d1_body["agent_prompt"]

        # 8. Path traversal & external URL rejection on scene_path override
        for bad_path, expected_codes in [
            ("../../etc/passwd", {400, 403}),
            ("/etc/passwd", {400, 403}),
            ("https://evil.example/scene.pen", {400, 403}),
            ("planning/scenes/invitations.txt", {400, 403}),
        ]:
            bad_res = client.post(
                "/workflows/studio/plan-workspaces/7/interface-shots/invitations/scene-diff",
                json={"scene_path": bad_path},
            )
            assert bad_res.status_code in expected_codes, f"Expected rejection for {bad_path}, got {bad_res.status_code}"


def test_format_visual_context_includes_scene_diff() -> None:
    """format_visual_context cleanly includes an attached OpenPencil scene_diff."""
    vc = {
        "screen": {"id": "invitations", "label": "Invitations", "route": "/vessel-invitations"},
        "elements": [],
        "pins": [],
        "scene_diff": {
            "has_changes": True,
            "total_changes": 2,
            "summary": "1 text edit, 1 style edit",
            "text_edits": [
                {
                    "name": "H1: Vessel Invitations",
                    "before": "Vessel Invitations",
                    "after": "Fleet Invitations",
                    "source_hint": {"file": "templates/invitations.html", "line": 6},
                }
            ],
            "style_edits": [
                {
                    "name": "BUTTON: Send Invite",
                    "changes": {"cornerRadius": {"before": 8.0, "after": 16.0}},
                    "source_hint": {"file": "templates/invitations.html", "line": 10},
                }
            ],
        },
    }
    text = dom_inspector.format_visual_context(vc)
    assert "## Active Visual Selection" in text
    assert "OpenPencil scene diff (2 changes): 1 text edit, 1 style edit" in text
    assert '"Vessel Invitations" -> "Fleet Invitations"' in text
    assert "source=templates/invitations.html:6" in text
    assert "cornerRadius" in text
    assert "source=templates/invitations.html:10" in text


def test_compile_double_sided_scene_splits_template_and_content_and_diffs_blast_radius() -> None:
    """Phase 3: Double-sided scene separates Side A (template) from Side B (page) and detects blast radius."""
    baseline = open_pencil_sync.compile_double_sided_scene(
        _sample_element_map(),
        screen_id="vessel_invitations",
        label="Vessel Invitations",
        route="/vessel-invitations",
        source_file="templates/invitations.html",
        template_name="app-shell",
        design_tokens={"colors": {"primary": "#00adef"}},
    )
    ds = baseline["double_sided"]
    assert ds["side_a"]["template"] == "app-shell"
    assert ds["side_a"]["locked"] is True
    assert ds["side_a"]["node_count"] >= 1
    assert ds["side_b"]["slot"] == "main"
    assert ds["side_b"]["node_count"] >= 1
    assert baseline["design_contract"]["colors"]["primary"] == "#00adef"

    # Standalone page (uses=none) keeps Side A empty
    standalone = open_pencil_sync.compile_double_sided_scene(
        _sample_element_map(),
        screen_id="landing",
        template_name="none",
    )
    assert standalone["double_sided"]["side_a"]["template"] == "none"
    assert standalone["double_sided"]["side_a"]["node_count"] == 0
    assert standalone["double_sided"]["side_b"]["node_count"] > 0

    # Edit only a Side B node -> template_blast_radius stays False
    edited = copy.deepcopy(baseline)
    b_node = edited["double_sided"]["side_b"]["children"][0]
    b_node["name"] = "MAIN: Updated"
    b_node["change"] = "edit"
    diff_page = open_pencil_sync.diff_double_sided_scenes(baseline, edited)
    assert diff_page["template_blast_radius"] is False
    assert len(diff_page["side_b"]["edited"]) == 1
    assert len(diff_page["side_a"]["existing_preserved"]) >= 1

    # Edit a Side A template node -> template_blast_radius becomes True
    edited_shell = copy.deepcopy(baseline)
    a_node = edited_shell["double_sided"]["side_a"]["children"][0]
    a_node["name"] = "HEADER: Changed"
    diff_shell = open_pencil_sync.diff_double_sided_scenes(baseline, edited_shell)
    assert diff_shell["template_blast_radius"] is True
    assert len(diff_shell["side_a"]["edited"]) == 1


def test_scene_save_undo_redo_conflict_and_html_round_trip(tmp_path: Path) -> None:
    """Phase 11: edit/save/reload preserves the scene; undo/redo restore exact states; conflict never overwrites."""
    planning_dir = tmp_path / "planning"
    planning_dir.mkdir(parents=True, exist_ok=True)
    (planning_dir / "invitations.elements.json").write_text(json.dumps(_sample_element_map()), encoding="utf-8")

    client = _make_client()
    fake_ws = {
        "id": 9,
        "project_id": 4,
        "root_path": str(planning_dir),
        "sitemap": {"nodes": [{"id": "invitations", "label": "Vessel Invitations", "route": "/vessel-invitations"}]},
    }
    fake_proj = SimpleNamespace(id=4, folder_location=str(tmp_path), startup_instructions="")
    base = "/workflows/studio/plan-workspaces/9/interface-shots/invitations"

    with patch("distr.core.planning.iface_shots._load", return_value=(fake_ws, fake_proj)):
        exported = client.post(f"{base}/export-scene", json={}).json()
        assert exported["revision"] == 1
        original = exported["scene"]

        # Edit: text + moved CTA + fill, then save against revision 1.
        edited = copy.deepcopy(original)
        header = edited["document"]["pages"][0]["frames"][0]["children"][0]
        header["children"][0]["characters"] = "Saved Headline"
        header["children"][1]["x"] = 1180.0
        header["children"][1]["width"] = 220.0
        header["children"][1]["fills"] = [{"type": "SOLID", "color": "#16a34a"}]

        saved = client.post(f"{base}/scene-save", json={"scene": edited, "expected_revision": 1})
        assert saved.status_code == 200, saved.text
        saved_body = saved.json()
        assert saved_body["revision"] == 2
        assert (tmp_path / "planning" / "scenes" / "invitations.pen").is_file()

        # Reload via status preserves the saved scene exactly.
        status = client.get(f"{base}/scene").json()
        assert status["revision"] == 2
        assert status["can_undo"] is True and status["can_redo"] is False
        reloaded_header = status["root_frame"]["children"][0]
        assert reloaded_header["children"][0]["characters"] == "Saved Headline"
        assert reloaded_header["children"][1]["x"] == 1180.0
        assert reloaded_header["children"][1]["fills"] == [{"type": "SOLID", "color": "#16a34a"}]

        # Re-rendered HTML contains the saved edit.
        html_res = client.get(f"{base}/scene-html")
        assert html_res.status_code == 200
        assert "Saved Headline" in html_res.json()["html"]
        assert "#16a34a" in html_res.json()["html"]

        # A conflicting save (stale expected_revision=1) is rejected with 409 and does not overwrite revision 2.
        stale = copy.deepcopy(edited)
        stale["document"]["pages"][0]["frames"][0]["children"][0]["children"][0]["characters"] = "Stale Overwrite"
        conflict = client.post(f"{base}/scene-save", json={"scene": stale, "expected_revision": 1})
        assert conflict.status_code == 409
        assert conflict.json()["current_revision"] == 2
        on_disk = json.loads((tmp_path / "planning" / "scenes" / "invitations.pen").read_text(encoding="utf-8"))
        assert on_disk["document"]["pages"][0]["frames"][0]["children"][0]["children"][0]["characters"] == "Saved Headline"
        assert on_disk["revision"] == 2

        # Undo restores the exact original document state; redo restores the exact saved edit.
        undone = client.post(f"{base}/scene-undo")
        assert undone.status_code == 200
        undone_body = undone.json()
        assert {k: v for k, v in undone_body["scene"].items() if k != "revision"} == {k: v for k, v in original.items() if k != "revision"}
        assert undone_body["can_redo"] is True
        assert undone_body["scene"]["document"]["pages"][0]["frames"][0]["children"][0]["children"][0]["characters"] == "Vessel Invitations"

        redone = client.post(f"{base}/scene-redo")
        assert redone.status_code == 200
        redone_body = redone.json()
        assert redone_body["scene"]["document"] == saved_body["scene"]["document"]
        assert redone_body["scene"]["document"]["pages"][0]["frames"][0]["children"][0]["children"][0]["characters"] == "Saved Headline"

        # Nothing further to redo -> conflict error, no mutation.
        nothing = client.post(f"{base}/scene-redo")
        assert nothing.status_code == 409
