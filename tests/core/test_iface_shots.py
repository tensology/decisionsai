"""Interface screenshot decisions. No browser is launched."""
from distr.core.planning.iface_shots import (
    NO_WEB,
    TERMINALS_DOWN,
    capture_plan,
    concrete_route,
    describe_targets,
)


def test_terminals_down_has_no_url():
    targets = describe_targets(False, [], "npm run dev http://127.0.0.1:5173")
    assert targets["terminals_up"] is False
    assert targets["frontend_url"] == ""
    assert targets["backend_url"] == ""
    assert targets["reason"] == TERMINALS_DOWN


def test_live_frontend_and_backend_urls_come_from_the_terminals():
    sessions = [
        {"command": "npm run dev", "urls": [{"url": "http://localhost:5173"}]},
        {"command": "python manage.py runserver", "urls": [{"url": "http://127.0.0.1:8000"}]},
    ]
    targets = describe_targets(True, sessions, "")
    assert targets["frontend_url"] == "http://localhost:5173"
    assert targets["backend_url"] == "http://127.0.0.1:8000"
    assert targets["reason"] == ""


def test_startup_instruction_url_is_used_only_while_terminals_are_up():
    targets = describe_targets(True, [{"command": "npm run dev", "urls": []}], "npm run dev http://127.0.0.1:5173")
    assert targets["frontend_url"] == "http://127.0.0.1:5173"
    assert targets["backend_url"] == ""


def test_python_without_a_url_is_not_given_one():
    targets = describe_targets(True, [{"command": "python tool.py", "urls": []}], "python tool.py")
    assert targets["frontend_url"] == ""
    assert targets["backend_url"] == ""
    assert targets["reason"] == NO_WEB


def test_concrete_route_rejects_a_pattern_or_a_host():
    assert concrete_route("/shop") == "/shop"
    assert concrete_route("/orders/:id") == ""
    assert concrete_route("https://example.com") == ""


def test_capture_plan_skips_a_down_project_and_reads_a_saved_file():
    down = describe_targets(False, [], "")
    assert capture_plan(down, lane="frontend", route="/shop", saved=False)["action"] == "skip"
    assert capture_plan(down, lane="frontend", route="/shop", saved=True)["action"] == "read"
    up = describe_targets(True, [{"command": "npm run dev", "urls": [{"url": "http://127.0.0.1:5173"}]}], "")
    grab = capture_plan(up, lane="frontend", route="/shop", saved=False)
    assert grab == {"action": "grab", "url": "http://127.0.0.1:5173/shop", "reason": ""}
    assert capture_plan(up, lane="ajax", route="/api/orders", saved=False)["action"] == "skip"


def test_production_url_comes_from_a_hostname_folder():
    from distr.core.planning.iface_shots import production_url
    assert production_url("/tmp/www.storefront.example.com") == "https://www.storefront.example.com"
    assert production_url("/tmp/DecisionsAI") == ""
    assert production_url("/tmp/app", "open https://www.storefront.example.com") == "https://www.storefront.example.com"


def test_capture_plan_falls_back_to_production_when_terminals_are_down():
    from distr.core.planning.iface_shots import capture_plan, describe_targets
    targets = describe_targets(False, [], "", production="https://www.storefront.example.com")
    assert targets["production_url"] == "https://www.storefront.example.com"
    assert targets["reason"] == ""
    grab = capture_plan(targets, lane="frontend", route="/shop", saved=False)
    assert grab == {"action": "grab", "url": "https://www.storefront.example.com/shop", "reason": ""}
    assert capture_plan(targets, lane="frontend", route="/shop", saved=True)["action"] == "read"
    assert capture_plan(targets, lane="frontend", route="/shop", saved=True, stale=True)["action"] == "read"
    assert capture_plan(targets, lane="frontend", route="/shop", saved=True, force=True)["action"] == "grab"


def test_clean_url_allows_only_the_project_production_host():
    from distr.core.planning.iface_shots import _clean_url
    allowed = {"www.storefront.example.com"}
    assert _clean_url("https://www.storefront.example.com/login", allowed).startswith("https://www.storefront.example.com")
    assert _clean_url("https://evil.example/login", allowed) == ""
    assert _clean_url("http://127.0.0.1:5173/shop", allowed).startswith("http://127.0.0.1")


def test_clear_shot_files_removes_screenshots_only(tmp_path):
    from distr.core.planning.iface_shots import _clear_shot_files
    (tmp_path / "checkout.png").write_bytes(b"png")
    (tmp_path / "checkout.json").write_text('{"captured_at": "2026-11-13T00:00:00+00:00", "screen_id": "checkout"}\n')
    (tmp_path / "iface-layout.json").write_text('{"nodes": {}, "v": 1}\n')
    (tmp_path / "27-flows-and-wireframes.wire").write_text("screen \"Home\"\n")
    (tmp_path / "orphan.json").write_text('{"captured_at": "2026-11-13T00:00:00+00:00", "screen_id": "orphan"}\n')
    cleared = _clear_shot_files(tmp_path)
    assert cleared >= 2
    assert not (tmp_path / "checkout.png").exists()
    assert not (tmp_path / "checkout.json").exists()
    assert (tmp_path / "iface-layout.json").exists()
    assert (tmp_path / "27-flows-and-wireframes.wire").exists()


def test_capture_plan_supports_organized_page_lanes():
    from distr.core.planning.iface_shots import capture_plan, describe_targets
    targets = describe_targets(
        True,
        [
            {"command": "npm run dev", "urls": [{"url": "http://127.0.0.1:5173"}]},
            {"command": "python manage.py runserver", "urls": [{"url": "http://127.0.0.1:8000"}]},
        ],
        "",
    )
    for lane in ("public", "auth", "app", "frontend"):
        assert capture_plan(targets, lane=lane, route="/login", saved=False) == {
            "action": "grab",
            "url": "http://127.0.0.1:5173/login",
            "reason": "",
        }
    assert capture_plan(targets, lane="backend", route="/admin", saved=False) == {
        "action": "grab",
        "url": "http://127.0.0.1:8000/admin",
        "reason": "",
    }
    assert capture_plan(targets, lane="ajax", route="/api/items", saved=False)["action"] == "skip"


def test_interface_shot_stencil_returns_richest_probed_layout_with_screen_id(tmp_path, monkeypatch):
    import json
    from distr.core.planning import iface_shots

    planning = tmp_path / "planning"
    planning.mkdir()
    (planning / "login.png").write_bytes(b"png")
    (planning / "login.json").write_text(json.dumps({
        "captured_at": "2026-12-06T09:00:00+00:00",
        "url": "https://www.storefront.example.com/login",
        "layouts": {
            "40": ['screen "Page" route=/login layout=v2 vw=1440', '  main flow=col'],
            "120": ['screen "Page" route=/login layout=v2 vw=1440', '  header flow=row', '  main flow=col'],
        },
        "layout": {"vw": 1440, "ph": 900, "phone": True},
    }), encoding="utf-8")
    monkeypatch.setattr(iface_shots, "_workspace_dirs", lambda wid: (str(tmp_path), ""))
    result = iface_shots.interface_shot_stencil(2, "login")
    assert result["has_stencil"] is True
    assert result["image"] == "/api/workflows/studio/plan-workspaces/2/interface-shots/login"
    assert 'id=login route=/login layout=v2' in result["stencil_source"]
    assert "header flow=row" in result["stencil_source"]


def test_interface_shot_stencil_svg_thumbnail(tmp_path, monkeypatch):
    import json
    from distr.core.planning import iface_shots

    planning = tmp_path / "planning"
    planning.mkdir()
    (planning / "home.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (planning / "home.json").write_text(json.dumps({
        "captured_at": "2026-12-07T09:00:00Z",
        "url": "http://example.test/",
        "layouts": {
            "120": [
                'screen "Home" device=desktop route="/" layout=v2 vw=1440 ph=900',
                '  header flow=row h=64 fill=dark',
                '  row flow=row gap=16',
                '    sidebar w=220',
                '    grid columns=4 gap=16',
                '      card h=180 rep=4 items="Adhesives|African Pride|Baking|Boxes"',
            ],
        },
        "layout": {"vw": 1440, "ph": 900},
    }), encoding="utf-8")
    monkeypatch.setattr(iface_shots, "_workspace_dirs", lambda wid: (str(tmp_path), ""))
    shot = iface_shots.interface_shot_file(2, "home", stencil=True)
    assert shot is not None
    assert shot[1] == "image/svg+xml"
    svg_text = shot[0].read_text(encoding="utf-8")
    assert "<svg" in svg_text and "<rect" in svg_text


def test_layout_probe_emits_distinct_items_for_repeats():
    from distr.core.planning.layout_probe import Node, _merge_repeats, to_lines

    root = Node(0, {"t": "body", "r": [0, 0, 1440, 900], "fl": "block"}, None)
    grid = Node(1, {"t": "div", "r": [0, 0, 1200, 300], "fl": "grid", "cols": 3}, None)
    grid.parent = root
    for idx, label in enumerate(("Adhesives", "African Pride", "Baking"), start=2):
        card = Node(idx * 10, {"t": "div", "r": [idx * 300, 0, 280, 240], "bg": [255, 255, 255, 1], "fl": "col"}, None)
        card.parent = grid
        txt = Node(idx * 10 + 1, {"t": "span", "r": [idx * 300 + 12, 200, 200, 20], "txt": label, "tb": 1}, None)
        txt.parent = card
        card.kids.append(txt)
        grid.kids.append(card)
    root.kids.append(grid)

    _merge_repeats(root)
    assert len(grid.kids) == 1
    assert grid.kids[0].rep == 3
    assert grid.kids[0].rep_labels == ["Adhesives", "African Pride", "Baking"]
    lines = to_lines(root, {"desktop": {"vw": 1440, "ph": 900}}, title="Home", route="/")
    joined = "\n".join(lines)
    assert 'rep=3 items="Adhesives|African Pride|Baking"' in joined


def test_interface_layout_round_trips_sticky_notes_and_preserves_them_on_pin_save(tmp_path, monkeypatch):
    import json
    from distr.core.planning import iface_shots

    monkeypatch.setattr(iface_shots, "_workspace_dirs", lambda wid: (str(tmp_path), ""))
    saved = iface_shots.save_interface_layout(
        9,
        {"home": {"x": 10, "y": 20, "pinned": True}},
        [
            {"id": "note-a", "text": "  Check the empty state  ", "x": 120.456, "y": 80.111},
            {"id": "bad id", "text": "reject", "x": 0, "y": 0},
            {"id": "note-b", "text": "   ", "x": 0, "y": 0},
        ],
    )
    assert saved["nodes"] == {"home": {"x": 10, "y": 20, "pinned": True}}
    assert saved["notes"] == [{"id": "note-a", "text": "Check the empty state", "x": 120.46, "y": 80.11}]
    stored = json.loads((tmp_path / ".planning" / "iface-layout.json").read_text(encoding="utf-8"))
    assert stored["notes"] == saved["notes"]

    # Older callers that PUT only nodes must not erase persisted notes.
    pinned = iface_shots.save_interface_layout(9, {"shop": {"x": 3, "y": 4, "pinned": True}})
    assert pinned["notes"] == saved["notes"]
    loaded = iface_shots.interface_layout(9)
    assert loaded["nodes"] == {"shop": {"x": 3, "y": 4, "pinned": True}}
    assert loaded["notes"] == saved["notes"]


def _pencil_scene_json(label="Welcome"):
    return {
        "format": "open-pencil-scene",
        "version": "1.0",
        "document": {
            "viewport": {"width": 1440, "height": 900},
            "pages": [{
                "frames": [{
                    "type": "FRAME", "x": 0, "y": 0, "width": 1440, "height": 900,
                    "fills": [{"type": "SOLID", "color": "rgba(255,255,255,1)"}],
                    "children": [
                        {"type": "TEXT", "x": 40, "y": 40, "width": 320, "height": 28,
                         "characters": label, "fontSize": 20,
                         "fills": [{"type": "SOLID", "color": "#111827"}]},
                        {"type": "RECTANGLE", "x": 40, "y": 110, "width": 220, "height": 48,
                         "cornerRadius": 8, "fills": [{"type": "SOLID", "color": "#2563eb"}]},
                    ],
                }],
            }],
        },
    }


def test_pencil_thumbnail_is_revision_cached_and_stays_on_the_pencil_lane(tmp_path, monkeypatch):
    import json
    import pytest
    from distr.core.planning import iface_shots

    planning = tmp_path / ".planning"
    (planning / "scenes").mkdir(parents=True)
    (planning / "home.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (planning / "scenes" / "home.pen").write_text(json.dumps(_pencil_scene_json()), encoding="utf-8")
    (planning / "scenes" / "solo.pen").write_text(json.dumps(_pencil_scene_json("Solo")), encoding="utf-8")
    monkeypatch.setattr(iface_shots, "_workspace_dirs", lambda wid: (str(tmp_path), ""))

    rows = iface_shots.interface_thumbnails(2, str(tmp_path))
    assert rows["home"]["status"] == "ready"
    assert rows["solo"]["status"] == "ready"
    assert rows["solo"]["src"].startswith("/api/workflows/studio/plan-workspaces/2/pencil-thumb/solo?v=")
    assert rows["home"]["key"] in rows["home"]["src"]

    path, media = iface_shots.pencil_thumbnail_file(2, "home")
    assert media == "image/svg+xml"
    first = path.read_text(encoding="utf-8")
    assert first.startswith("<svg") and "Welcome" in first

    changed = _pencil_scene_json("Updated")
    (planning / "scenes" / "home.pen").write_text(json.dumps(changed), encoding="utf-8")
    rows2 = iface_shots.interface_thumbnails(2, str(tmp_path))
    assert rows2["home"]["key"] != rows["home"]["key"]
    path2, _ = iface_shots.pencil_thumbnail_file(2, "home")
    assert "Updated" in path2.read_text(encoding="utf-8")

    with pytest.raises(ValueError):
        iface_shots.pencil_thumbnail_file(2, "../home")
    with pytest.raises(LookupError):
        iface_shots.pencil_thumbnail_file(2, "ghost")


def test_pencil_thumbnail_uses_saved_stencil_and_marks_missing_pages(tmp_path, monkeypatch):
    import json
    from distr.core.planning import iface_shots

    planning = tmp_path / ".planning"
    planning.mkdir()
    (planning / "home.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (planning / "home.json").write_text(json.dumps({
        "captured_at": "2026-12-07T09:00:00Z",
        "layouts": {"120": [
            'screen "Home" route="/" layout=v2 vw=1440 ph=900',
            '  header flow=row h=64',
            '  card h=180',
        ]},
    }), encoding="utf-8")
    (planning / "empty.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    monkeypatch.setattr(iface_shots, "_workspace_dirs", lambda wid: (str(tmp_path), ""))

    rows = iface_shots.interface_thumbnails(2, str(tmp_path))
    assert rows["home"]["status"] == "ready"
    assert rows["empty"] == {"src": "", "status": "missing", "key": ""}
    path, media = iface_shots.pencil_thumbnail_file(2, "home")
    assert media == "image/svg+xml"
    assert "<rect" in path.read_text(encoding="utf-8")


def test_sitemap_overview_exposes_pencil_thumbnail_for_verified_scene(tmp_path, monkeypatch):
    import hashlib
    import json
    from distr.core.planning import sitemap_overview

    root = tmp_path
    inv_dir = root / "page-inventory-phase1"
    inv_dir.mkdir(parents=True)
    (inv_dir / "project-2.json").write_text(json.dumps({
        "project": 2, "name": "Shop", "dry_runs": ["v1"],
        "templates": [{"id": "home", "route": "/", "access": "public"}],
        "matrix": [], "unresolved": [],
    }), encoding="utf-8")
    states_dir = root / "page-states-phase2" / "final" / "2"
    states_dir.mkdir(parents=True)
    (states_dir / "catalogue.json").write_text(json.dumps({
        "project": 2, "inventory": "v1",
        "results": [{"job": {"page_id": "home", "role": "guest", "state": "default", "viewport": "desktop"},
                     "status": "verified", "final": "/", "viewport": "desktop"}],
    }), encoding="utf-8")
    pencil_dir = root / "pencil-phase4" / "2"
    pencil_dir.mkdir(parents=True)
    scene = "a" * 64
    data = {"project": 2, "inventory": "v1", "scenes": [{
        "page_id": "home", "role": "guest", "state": "default", "viewport": "desktop",
        "id": "scene-1", "source": "desktop", "status": "candidate", "scene": scene, "unsupported": [],
    }]}
    digest = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    (pencil_dir / f"{digest}.json").write_text(json.dumps(data), encoding="utf-8")
    (pencil_dir / "history.json").write_text(json.dumps([digest]), encoding="utf-8")

    page = sitemap_overview.overview(2, root)["pages"][0]
    variant = page["variants"][0]
    assert variant["outline"] == scene
    assert variant["pencil"] == scene
