"""Phase 3 tests for Visual-to-Agent Context Loop (spatial context + before/after wipe diff)."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from distr.core.planning import conversation, dom_inspector, iface_shots
from distr.gui.web.routes.development.models import PlanMessageRequest
from distr.gui.web.routes.development.planning import register_routes


def _make_client() -> TestClient:
    app = FastAPI()
    router = APIRouter()
    register_routes(router, templates=None)
    app.include_router(router)
    return TestClient(app)


def test_format_visual_context_elements_pins_and_screens() -> None:
    """format_visual_context formats screen, elements, pins, source hints, and multi-screen selection."""
    assert dom_inspector.format_visual_context(None) == ""
    assert dom_inspector.format_visual_context({}) == ""
    assert dom_inspector.format_visual_context({"screen": {}, "elements": [], "pins": []}) == ""

    payload = {
        "screen": {
            "id": "vessel_invitations",
            "label": "Vessel Invitations",
            "route": "/vessel-invitations",
            "viewport": "wide",
            "source_file": "templates/invitations.html",
        },
        "elements": [
            {
                "selector": "button.invite-cta",
                "tag": "BUTTON",
                "text": "Send   Invite\nNow",
                "rect": {"x": 42, "y": 120, "w": 180, "h": 40},
                "styles": {
                    "display": "inline-flex",
                    "gap": "8px",
                    "padding": "8px 16px",
                    "margin": "0px",
                    "fontSize": "14px",
                    "color": "rgb(255, 255, 255)",
                },
                "source_hint": {"file": "templates/invitations.html", "line": 42, "match_kind": "testid"},
            },
            {
                "selector": ".bad-path",
                "tag": "div",
                "text": "Traversal test",
                "source_hint": {"file": "../../etc/passwd", "line": 1},
            },
        ],
        "pins": [
            {
                "id": "pin-1",
                "intent": "layout",
                "note": "Align CTA with header baseline",
                "selector": "button.invite-cta",
                "source_hint": {"file": "templates/invitations.html", "line": 42},
            },
            {
                "id": "pin-2",
                "intent": "bogus_intent",
                "note": "Check copy tone",
                "selector": "h1",
            },
        ],
        "selected_screens": [
            {
                "id": "home",
                "label": "Home",
                "route": "/",
                "auth_zone": "public",
                "source_file": "templates/home.html",
            },
            {
                "id": "invitations",
                "label": "Invitations",
                "route": "/vessel-invitations",
                "auth_zone": "workspace",
                "source_file": "../escape.html",
            },
        ],
    }

    text = dom_inspector.format_visual_context(payload)
    assert "## Active Visual Selection" in text
    assert 'Active screen: "Vessel Invitations" | route=/vessel-invitations | id=vessel_invitations | viewport=wide | source=templates/invitations.html' in text
    assert "<button>" in text
    assert "selector=`button.invite-cta`" in text
    assert 'text="Send Invite Now"' in text
    assert "box=180x40@42,120" in text
    assert "display=inline-flex" in text
    assert "margin=0px" not in text
    assert "source=templates/invitations.html:42" in text
    assert "../../etc/passwd" not in text
    assert "../escape.html" not in text
    assert '#1 [layout] (pin-1) | "Align CTA with header baseline"' in text
    assert '#2 [note] (pin-2) | "Check copy tone"' in text
    assert 'Selected screens (2):' in text
    assert '"Home" | route=/ | id=home | zone=public | source=templates/home.html' in text


def test_format_visual_context_bounding_and_truncation() -> None:
    """format_visual_context caps item counts and enforces max_chars cleanly."""
    payload = {
        "elements": [
            {
                "selector": f".card-{i} > .title",
                "tag": "div",
                "text": f"Long repeated element label number {i} " + ("x" * 120),
                "rect": {"x": i, "y": i, "w": 200, "h": 50},
            }
            for i in range(30)
        ],
        "pins": [
            {"id": f"pin-{i}", "intent": "copy", "note": f"Pin note {i} " + ("y" * 200)}
            for i in range(30)
        ],
    }
    bounded = dom_inspector.format_visual_context(payload, max_chars=900)
    assert len(bounded) <= 900
    assert bounded.endswith("... (visual selection truncated)")
    assert "Selected elements (12, 18 omitted):" in bounded


def test_plan_chat_request_accepts_and_injects_visual_context() -> None:
    """PlanMessageRequest accepts optional visual_context and _turn injects it into system prompt."""
    # 1. Backwards-compatible when omitted
    req_plain = PlanMessageRequest(message="Update hero", provider="openai", model_name="gpt-4o")
    assert req_plain.visual_context is None

    # 2. Accepts structured visual_context
    vc = {
        "screen": {"id": "invitations", "label": "Invitations", "route": "/vessel-invitations"},
        "elements": [{"tag": "h1", "selector": "#page-title", "text": "Invitations", "source_hint": {"file": "templates/invitations.html", "line": 12}}],
        "pins": [{"id": "pin-1", "intent": "copy", "note": "Make title shorter", "selector": "#page-title"}],
    }
    req_vc = PlanMessageRequest(
        message="Tighten the header",
        provider="openai",
        model_name="gpt-4o",
        visual_context=vc,
    )
    assert req_vc.visual_context == vc

    # 3. Verify _turn injects ## Active Visual Selection only when visual_context is provided
    captured_messages: list[list[dict]] = []

    def fake_stream(_provider, _model, messages, _settings, **_kw):
        captured_messages.append(messages)
        yield json.dumps({"reply": "Done.", "edits": []})

    fake_ws = {
        "id": 9,
        "project_id": 1,
        "board_name": "Charter",
        "items": [],
    }
    fake_conv = {"messages": [{"role": "user", "content": "Tighten the header"}]}

    with patch.object(conversation, "_claim", return_value=(101, 102)), \
         patch.object(conversation, "update_development_model_route"), \
         patch.object(conversation, "_workspace", return_value=fake_ws), \
         patch.object(conversation, "_prior_context", return_value=([], {}, None)), \
         patch("distr.core.planning.assets.context_assets", return_value=[]), \
         patch("distr.core.planning.assets.source_context", return_value={}), \
         patch("distr.core.planning.assets.list_assets", return_value=[]), \
         patch("distr.core.planning.chats.auto_compact", return_value=""), \
         patch.object(conversation, "get_conversation", return_value=fake_conv), \
         patch("distr.core.planning.plan_memory.recall", return_value=[]), \
         patch("distr.core.planning.plan_memory.record_turn"), \
         patch.object(conversation, "get_session") as mock_sess, \
         patch.object(conversation, "_finish"), \
         patch.object(conversation, "load_settings_from_db", return_value={}), \
         patch.object(conversation.runtime, "create_stream", side_effect=fake_stream):
        mock_db = mock_sess.return_value.__enter__.return_value
        mock_db.get.return_value = SimpleNamespace(params="{}")

        conversation.send_message(
            9,
            message="Tighten the header",
            provider="openai",
            model_name="gpt-4o",
            visual_context=vc,
        )
        conversation.send_message(
            9,
            message="Plain question",
            provider="openai",
            model_name="gpt-4o",
            visual_context=None,
        )

    assert len(captured_messages) == 2
    sys_with_vc = captured_messages[0][0]["content"]
    sys_without_vc = captured_messages[1][0]["content"]
    assert "## Active Visual Selection" in sys_with_vc
    assert "templates/invitations.html:12" in sys_with_vc
    assert "[copy]" in sys_with_vc
    assert "## Active Visual Selection" not in sys_without_vc


def test_before_after_snapshot_archive_serve_and_clear(tmp_path: Path) -> None:
    """Before/after helpers and HTTP routes archive, recapture, serve, and clear .before.png safely."""
    planning_dir = tmp_path / ".planning"
    planning_dir.mkdir(parents=True, exist_ok=True)
    desktop_shot = planning_dir / "home.png"
    phone_shot = planning_dir / "home.phone.png"
    desktop_shot.write_bytes(b"PNG_BEFORE_DESKTOP")
    phone_shot.write_bytes(b"PNG_BEFORE_PHONE")

    # Initially no before snapshot exists
    assert iface_shots.has_before_shot(str(tmp_path), "home", str(planning_dir)) is False

    client = _make_client()
    fake_ws = {
        "id": 11,
        "project_id": 4,
        "root_path": str(planning_dir),
        "sitemap": {"nodes": [{"id": "home", "route": "/", "lane": "public"}]},
    }
    fake_proj = SimpleNamespace(id=4, folder_location=str(tmp_path), startup_instructions="")

    with patch("distr.core.planning.iface_shots._workspace_dirs", return_value=(str(tmp_path), str(planning_dir))), \
         patch("distr.core.planning.iface_shots._load", return_value=(fake_ws, fake_proj)):
        # GET /before returns 404 when absent
        res_404 = client.get("/workflows/studio/plan-workspaces/11/interface-shots/home/before")
        assert res_404.status_code == 404

        # POST /diff-recapture archives old PNGs as .before.png and recaptures
        def fake_capture(workspace_id, *, screen_id, route, lane, force=False):
            desktop_shot.write_bytes(b"PNG_AFTER_DESKTOP")
            phone_shot.write_bytes(b"PNG_AFTER_PHONE")
            return {
                "image": f"/api/workflows/studio/plan-workspaces/{workspace_id}/interface-shots/{screen_id}",
                "reason": "",
                "captured_at": "2026-12-27T21:30:00+00:00",
                "current": True,
                "health": {"status_code": 200},
            }

        with patch("distr.core.planning.iface_shots.capture_interface_shot", side_effect=fake_capture), \
             patch("distr.core.planning.dom_inspector.workspace_element_map", return_value={"elements": [{"id": "el-1"}]}):
            diff_res = client.post(
                "/workflows/studio/plan-workspaces/11/interface-shots/home/diff-recapture",
                json={"route": "/", "lane": "public"},
            )
        assert diff_res.status_code == 200
        body = diff_res.json()
        assert body["before_available"] is True
        assert body["before_url"] == "/api/workflows/studio/plan-workspaces/11/interface-shots/home/before"
        assert body["after_url"] == "/api/workflows/studio/plan-workspaces/11/interface-shots/home"
        assert body["health"] == {"status_code": 200}
        assert body["elements"] == [{"id": "el-1"}]
        assert body["captured_at"] == "2026-12-27T21:30:00+00:00"

        # GET /before serves archived desktop and phone snapshots
        res_desktop = client.get("/workflows/studio/plan-workspaces/11/interface-shots/home/before")
        assert res_desktop.status_code == 200
        assert res_desktop.content == b"PNG_BEFORE_DESKTOP"

        res_phone = client.get("/workflows/studio/plan-workspaces/11/interface-shots/home/before?phone=true")
        assert res_phone.status_code == 200
        assert res_phone.content == b"PNG_BEFORE_PHONE"

        # DELETE /before clears both archived snapshots
        del_res = client.delete("/workflows/studio/plan-workspaces/11/interface-shots/home/before")
        assert del_res.status_code == 200
        assert del_res.json() == {"screen_id": "home", "cleared": True, "before_available": False}
        assert not (planning_dir / "home.before.png").exists()
        assert not (planning_dir / "home.phone.before.png").exists()

        # Subsequent GET /before returns 404 again
        res_after_del = client.get("/workflows/studio/plan-workspaces/11/interface-shots/home/before")
        assert res_after_del.status_code == 404
