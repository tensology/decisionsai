"""Section 3 Phase 1: One saved design revision binding and project-themed HTML rendering."""
from __future__ import annotations

import json
from pathlib import Path

from distr.core.planning import iface_shots, open_pencil_sync, project_theme


def _make_sample_project(tmp_path: Path) -> Path:
    root = tmp_path / "sample-shop"
    (root / "frontend" / "src").mkdir(parents=True)
    (root / "backend" / "webapp" / "core").mkdir(parents=True)
    (root / "frontend" / "src" / "index.css").write_text(
        "html, body { font-family: 'Arimo', ui-sans-serif, sans-serif; }\n",
        encoding="utf-8",
    )
    (root / "backend" / "webapp" / "core" / "brand-colors.json").write_text(
        json.dumps({"brand": {"blue": "#00adef", "ink": "#082f49", "on-blue": "#ffffff"}}),
        encoding="utf-8",
    )
    (root / ".planning").mkdir(parents=True)
    (root / ".planning" / "orders.elements.json").write_text(
        json.dumps(
            {
                "viewport": {"width": 1280, "height": 900},
                "elements": [
                    {
                        "id": "hdr-1",
                        "tag": "header",
                        "role": "banner",
                        "text": "Site Header",
                        "rect": {"x": 0, "y": 0, "w": 1280, "h": 72},
                        "styles": {"bg": "#00adef", "color": "#ffffff"},
                    },
                    {
                        "id": "h1-orders",
                        "tag": "h1",
                        "text": "My Orders",
                        "rect": {"x": 32, "y": 96, "w": 320, "h": 40},
                        "styles": {"color": "#082f49", "fontSize": "28px", "fontWeight": "700"},
                    },
                    {
                        "id": "ftr-1",
                        "tag": "footer",
                        "role": "contentinfo",
                        "text": "Footer",
                        "rect": {"x": 0, "y": 820, "w": 1280, "h": 80},
                        "styles": {"bg": "#082f49", "color": "#ffffff"},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    return root


def test_project_theme_discovers_brand_json_and_font_past_backend_files(tmp_path: Path):
    root = _make_sample_project(tmp_path)
    # Create >300 non-theme backend files to prove _walk does not starve theme files
    py_dir = root / "backend" / "noise"
    py_dir.mkdir(parents=True)
    for i in range(320):
        (py_dir / f"mod_{i:03d}.py").write_text("# noise\n", encoding="utf-8")

    manifest = project_theme.derive_base_template(root)
    assert manifest is not None
    tokens = manifest["config"]["tokens"]
    assert tokens["color.accent"] == "#00adef"
    assert tokens["color.ink"] == "#082f49"
    assert "Arimo" in tokens["font.family"]


def test_one_saved_design_binds_card_editor_html_and_invalidates_stale_thumb(tmp_path: Path):
    root = _make_sample_project(tmp_path)
    exported = open_pencil_sync.export_screen_scene(
        root, "orders", label="Orders", route="/shop/orders", planning_dir=root / ".planning"
    )
    assert exported["revision"] == 1
    assert exported["digest"]
    assert exported["layer_ids"]

    # Card thumbnail record matches rev 1 digest
    thumbs_v1 = iface_shots.interface_thumbnails(4, str(root))
    assert thumbs_v1["orders"]["source"] == "scene"
    assert thumbs_v1["orders"]["revision"] == 1
    assert thumbs_v1["orders"]["digest"] == exported["digest"]
    key_v1 = thumbs_v1["orders"]["key"]

    # Edit a text layer and save rev 2
    scene_v2 = exported["scene"]
    for node in open_pencil_sync._iter_scene_nodes(scene_v2):
        if node.get("characters") == "My Orders":
            node["characters"] = "Customer Orders"
            break
    saved = open_pencil_sync.save_screen_scene(root, "orders", scene_v2, expected_revision=1)
    assert saved["revision"] == 2
    assert saved["digest"] != exported["digest"]
    assert saved["layer_ids"] == exported["layer_ids"]

    # Stale cached thumb was invalidated and regenerated for rev 2
    thumbs_v2 = iface_shots.interface_thumbnails(4, str(root))
    assert thumbs_v2["orders"]["revision"] == 2
    assert thumbs_v2["orders"]["digest"] == saved["digest"]
    assert thumbs_v2["orders"]["key"] != key_v1

    # Served HTML carries project shell landmarks, real tokens/fonts, responsive CSS, and rev/digest
    html = open_pencil_sync.render_scene_to_html(
        saved["scene"], project_root=root, asset_base_url="https://www.merrypak.co.za"
    )
    assert 'data-scene-revision="2"' in html
    assert f'data-scene-digest="{saved["digest"]}"' in html
    assert "--wf-color-accent: #00adef" in html
    assert "Arimo" in html
    assert "@media (max-width:768px)" in html
    assert "<header " in html
    assert "<footer " in html
    assert "Customer Orders" in html
    assert '<base href="https://www.merrypak.co.za/">' in html

    # Undo restores rev 3 with original text and updates thumbnail digest again
    undone = open_pencil_sync.undo_screen_scene(root, "orders")
    assert undone["revision"] == 3
    thumbs_v3 = iface_shots.interface_thumbnails(4, str(root))
    assert thumbs_v3["orders"]["revision"] == 3
    assert thumbs_v3["orders"]["digest"] == undone["digest"]
