"""Playwright end-to-end UI tests for multi-agent group conversations."""
from __future__ import annotations

import contextlib
import os
import re
import socket
import threading
import time
from pathlib import Path
from unittest.mock import Mock

import pytest
import uvicorn
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from playwright.sync_api import expect, sync_playwright
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parents[2]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def group_ui_server(monkeypatch, tmp_path):
    from distr.core import agent_capabilities, agent_groups, chat, chat_agents, chat_turns, db, orchestrator_memory, settings, signals
    from distr.core.db import Base, Settings
    from distr.core.memory import files as memfiles
    from distr.core.services import settings_service
    from distr.gui.web.routes import chat as routes
    from distr.gui.web.routes.settings import skins
    from distr.gui.web.security import get_internal_api_token
    import distr.core.db.orchestrator  # noqa: F401

    engine = create_engine(
        f"sqlite:///{tmp_path / 'group_ui.db'}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextlib.contextmanager
    def session_provider():
        session = factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def load():
        with session_provider() as session:
            row = session.query(Settings).first()
            return {col.name: getattr(row, col.name) for col in Settings.__table__.columns} if row else {}

    def save(values):
        with session_provider() as session:
            row = session.query(Settings).first()
            for key, value in values.items():
                if hasattr(row, key):
                    setattr(row, key, value)

    for module in (db, chat, chat_agents, chat_turns, routes, agent_groups, agent_capabilities, orchestrator_memory):
        monkeypatch.setattr(module, "get_session", session_provider)
    for module in (settings, settings_service, routes):
        monkeypatch.setattr(module, "load_settings_from_db", load)
    for module in (settings, settings_service):
        monkeypatch.setattr(module, "save_settings_to_db", save)
    monkeypatch.setattr(orchestrator_memory, "ensure_orchestrator_memory_tables", lambda: None)
    monkeypatch.setattr(memfiles, "default_memory_dir", lambda: tmp_path)
    monkeypatch.setattr(signals, "signal_manager", Mock())

    with session_provider() as session:
        session.add(Settings(selected_oracle="oracle", owner_display_name="the owner"))

    ids = {}
    for name, role in (("Hayley", "Lead coordinator"), ("Ada", "Backend reviewer")):
        chat_id, _ = chat.ChatService.create_new_chat(
            title=name,
            agent_name=name,
            agent_role=role,
            skin_name="oracle",
            llm_provider="openai",
            llm_model="gpt-4o",
            tts_provider="kokoro",
            tts_voice="af_sky",
            activate=False,
        )
        with session_provider() as session:
            ids[name] = chat_agents.agent_for_conversation(session, chat_id).id
        ids[name + ":chat"] = chat_id

    agent_groups.set_primary(ids["Hayley"])
    save({"agent_current_chat_id": ids["Hayley:chat"], "last_chat_id": ids["Hayley:chat"]})

    # Seed a second group for mid-stream group switching test.
    second_group = agent_groups.create_group([ids["Hayley"], ids["Ada"]], title="Backup Squad")

    slow_release = threading.Event()
    slow_started = threading.Event()

    def fake_stream(agent, messages, emit):
        last_user = ""
        for msg in reversed(messages):
            if msg.get("role") == "user":
                last_user = str(msg.get("content") or "")
                break
        if "HOLD_STREAM" in last_user:
            slow_started.set()
            emit({"type": "token", "agent_id": agent.id, "text": "Working..."})
            slow_release.wait(timeout=4.0)
            emit({"type": "token", "agent_id": agent.id, "text": "LEAKED_AFTER_SWITCH"})
            return "Working... LEAKED_AFTER_SWITCH"
        if agent.name == "Hayley":
            emit({"type": "tool_progress", "agent_id": agent.id, "tool": "development_overview", "summary": "ok"})
            emit({"type": "token", "agent_id": agent.id, "text": "Checked projects. "})
            emit({"type": "token", "agent_id": agent.id, "text": "@Ada please confirm."})
            return "Checked projects. @Ada please confirm."
        emit({"type": "token", "agent_id": agent.id, "text": "Confirmed on backend."})
        return "Confirmed on backend."

    monkeypatch.setattr(agent_groups, "_stream_agent", fake_stream)

    app = FastAPI()
    internal_token = get_internal_api_token()
    app.state.internal_api_token = internal_token
    static_dir = ROOT / "distr/gui/web/static"
    templates_dir = ROOT / "distr/gui/web/templates"
    assets_dir = ROOT / "assets"

    app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")
    app.mount("/settings/static/js", StaticFiles(directory=str(static_dir / "settings/js")), name="settings_js")
    app.mount("/agents/static/css", StaticFiles(directory=str(static_dir / "chat/css")), name="agents_css")
    app.mount("/agents/static/js", StaticFiles(directory=str(static_dir / "chat/js")), name="agents_js")
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    app.include_router(routes.create_routes(templates_dir / "chat", base_path="/agents"), prefix="/api")
    skins_router = APIRouter()
    skins.register_routes(skins_router, None)
    app.include_router(skins_router, prefix="/api")

    page_templates = Jinja2Templates(directory=str(templates_dir))
    page_templates.env.globals["static_v"] = lambda _p="": "test"

    @app.get("/agents/", response_class=HTMLResponse)
    async def agents_page(request: Request):
        return page_templates.TemplateResponse(
            request,
            "chat/chat.html",
            {
                "base_path": "/agents",
                "internal_api_token": internal_token,
                "app_version": "test",
                "chat_js_mtime": "test",
                "development_timer_menu": [],
            },
        )

    @app.get("/api/diagnostics/ui-stall")
    @app.post("/api/diagnostics/ui-stall")
    async def noop_diag():
        return JSONResponse({"ok": True})

    @app.get("/api/events/stream")
    async def noop_events():
        from fastapi.responses import StreamingResponse

        async def empty_sse():
            yield ": ok\n\n"

        return StreamingResponse(empty_sse(), media_type="text/event-stream")

    @app.get("/api/events/{rest:path}")
    @app.post("/api/events/{rest:path}")
    async def noop_events_other(rest: str):
        return JSONResponse({"ok": True, "events": []})

    @app.get("/api/last-agent-conversation")
    @app.put("/api/last-agent-conversation")
    async def noop_last():
        return JSONResponse({"ok": True})

    @app.get("/api/tts/providers")
    async def noop_tts_providers():
        return JSONResponse([])

    @app.get("/api/llms/available-providers")
    async def noop_avail_providers():
        return JSONResponse({"providers": []})

    @app.get("/api/llms/s2s-locks")
    async def noop_s2s_locks():
        return JSONResponse({"s2s_active": False})

    @app.get("/api/agent-conversations/{chat_id}/turns")
    async def noop_turns(chat_id: int):
        return JSONResponse({"turns": []})

    @app.get("/api/general")
    @app.get("/api/llm/providers")
    @app.get("/api/settings/models")
    @app.get("/api/tts/voices")
    async def noop_settings_json():
        return JSONResponse({})

    port = _free_port()
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    for _ in range(50):
        if server.started:
            break
        time.sleep(0.05)
    assert server.started

    try:
        yield {
            "url": f"http://127.0.0.1:{port}/agents/",
            "ids": ids,
            "second_group": second_group,
            "slow_started": slow_started,
            "slow_release": slow_release,
        }
    finally:
        slow_release.set()
        server.should_exit = True
        thread.join(timeout=5)
        engine.dispose()


def _maybe_screenshot(page, name: str) -> None:
    out_dir = os.environ.get("DECISIONS_GROUP_UI_SCREENSHOT_DIR", "").strip()
    if out_dir:
        dest = Path(out_dir)
        dest.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(dest / name), full_page=False)


def test_group_chat_end_to_end_ui_desktop_and_mobile(group_ui_server):
    url = group_ui_server["url"]
    slow_started = group_ui_server["slow_started"]
    slow_release = group_ui_server["slow_release"]

    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        context = browser.new_context(viewport={"width": 1280, "height": 800})
        page = context.new_page()

        page_errors: list[str] = []
        console_errors: list[str] = []
        failed_requests: list[str] = []
        page.on("pageerror", lambda err: page_errors.append(str(err)))
        page.on("console", lambda msg: console_errors.append(msg.text) if msg.type == "error" else None)
        page.on(
            "response",
            lambda res: failed_requests.append(f"{res.status} {res.url}")
            if res.status >= 400
            else None,
        )

        page.goto(url, wait_until="networkidle")
        expect(page.locator("#groupList .group-item")).to_have_count(1)

        # Create a new group via modal
        page.click("#newGroupBtn")
        expect(page.locator("#newGroupModal")).to_be_visible()
        page.fill("#newGroupName", "Alpha Launch")
        page.locator("#newGroupAgents input[type='checkbox']").nth(0).check()
        page.locator("#newGroupAgents input[type='checkbox']").nth(1).check()
        _maybe_screenshot(page, "group-modal-desktop.png")
        page.click("#newGroupSave")

        expect(page.locator("#groupView")).to_be_visible()
        expect(page.locator("#groupViewTitle")).to_have_text("Alpha Launch")
        expect(page.locator(".group-empty-state")).to_be_visible()

        # Sidebar refresh (loadChats) must NOT strip .active from the open group row
        alpha_row = page.locator("#groupList .group-item", has_text="Alpha Launch")
        expect(alpha_row).to_have_class(re.compile(r".*\bactive\b.*"))
        page.evaluate("() => loadChats()")
        page.wait_for_timeout(150)
        expect(alpha_row).to_have_class(re.compile(r".*\bactive\b.*"))

        # Right-clicking a group row opens #groupContextMenu instead of immediately deleting
        alpha_row.click(button="right")
        menu = page.locator("#groupContextMenu")
        expect(menu).to_be_visible()
        expect(menu.locator("[data-action='open']")).to_have_text("Open")
        expect(menu.locator("[data-action='edit']")).to_have_text("Edit group")
        expect(menu.locator("[data-action='remove']")).to_have_text("Remove group")
        expect(page.locator("#decisions-confirm-title")).to_have_count(0)
        menu_box = menu.bounding_box()
        assert menu_box and menu_box["x"] >= 8 and menu_box["x"] + menu_box["width"] <= 1280
        _maybe_screenshot(page, "group-context-menu-desktop.png")

        # Escape closes the context menu
        page.keyboard.press("Escape")
        expect(menu).to_be_hidden()

        # Context menu 'Remove group' opens confirmation dialog, and Cancel leaves the group intact
        backup_row = page.locator("#groupList .group-item", has_text="Backup Squad")
        backup_row.click(button="right")
        expect(menu).to_be_visible()
        menu.locator("[data-action='remove']").click()
        expect(menu).to_be_hidden()
        expect(page.locator("#decisions-confirm-title")).to_have_text("Remove group")
        page.locator("button:has-text('Cancel')").last.click()
        expect(page.locator("#decisions-confirm-title")).to_have_count(0)
        expect(page.locator("#groupList .group-item")).to_have_count(2)

        # Context menu 'Edit group' opens the edit modal for that group
        alpha_row.click(button="right")
        menu.locator("[data-action='edit']").click()
        expect(page.locator("#newGroupModal")).to_be_visible()
        expect(page.locator("#newGroupName")).to_have_value("Alpha Launch")
        page.click("#newGroupClose")
        expect(page.locator("#newGroupModal")).to_be_hidden()

        # Mention autocomplete includes @all and group members
        page.fill("#groupInput", "@")
        expect(page.locator("#groupMentionMenu")).to_be_visible()
        expect(page.locator("#groupMentionMenu .group-mention-option", has_text="all")).to_be_visible()
        expect(page.locator("#groupMentionMenu .group-mention-option", has_text="Hayley")).to_be_visible()
        _maybe_screenshot(page, "group-mention-desktop.png")
        page.keyboard.press("Escape")
        expect(page.locator("#groupMentionMenu")).to_be_hidden()

        # Send message -> Hayley streams tool + delegates to Ada -> both messages appear
        page.fill("#groupInput", "@Hayley check status")
        page.click("#groupSendButton")
        expect(page.locator("#groupMessages .group-message.assistant")).to_have_count(2)
        expect(page.locator("#groupMessages")).to_contain_text("Checked projects.")
        expect(page.locator("#groupMessages")).to_contain_text("Confirmed on backend.")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        _maybe_screenshot(page, "group-thread-desktop.png")

        # Edit group title via header button
        page.click("#groupAddMemberBtn")
        expect(page.locator("#newGroupModal")).to_be_visible()
        expect(page.locator("#newGroupName")).to_have_value("Alpha Launch")
        page.fill("#newGroupName", "Alpha Core")
        page.click("#newGroupSave")
        expect(page.locator("#groupViewTitle")).to_have_text("Alpha Core")

        # Stop button cancels an in-flight stream cleanly and restores send button
        slow_started.clear()
        slow_release.clear()
        page.fill("#groupInput", "@Hayley HOLD_STREAM")
        page.click("#groupSendButton")
        assert slow_started.wait(timeout=3.0)
        expect(page.locator("#groupStopButton")).to_be_visible()
        page.click("#groupStopButton")
        expect(page.locator("#groupMessages")).to_contain_text("Stopped.")
        expect(page.locator("#groupSendButton")).to_be_visible()
        page.wait_for_timeout(300)
        slow_release.set()
        page.wait_for_timeout(150)
        expect(page.locator("#groupMessages")).not_to_contain_text("LEAKED_AFTER_SWITCH")

        # Mid-stream switch to Backup Squad must abort cleanly and NOT leak tokens
        slow_started.clear()
        slow_release.clear()
        page.fill("#groupInput", "@Hayley HOLD_STREAM")
        page.click("#groupSendButton")
        assert slow_started.wait(timeout=3.0)
        expect(page.locator("#groupStopButton")).to_be_visible()

        page.locator("#groupList .group-item", has_text="Backup Squad").click()
        expect(page.locator("#groupViewTitle")).to_have_text("Backup Squad")
        page.wait_for_timeout(300)
        slow_release.set()
        page.wait_for_timeout(200)
        expect(page.locator("#groupMessages")).not_to_contain_text("LEAKED_AFTER_SWITCH")
        expect(page.locator("#groupMessages")).not_to_contain_text("Working...")

        # Clicking an agent row in #chatList exits group view cleanly, then re-opening returns to group
        page.locator("#chatList .chat-item").first.click()
        expect(page.locator("#groupView")).to_be_hidden()
        page.locator("#groupList .group-item", has_text="Alpha Core").click()
        expect(page.locator("#groupView")).to_be_visible()

        # Mobile viewport check (390x844): Alpha Core is open full-screen, back button reveals sidebar
        page.set_viewport_size({"width": 390, "height": 844})
        expect(page.locator("#groupViewTitle")).to_have_text("Alpha Core")
        expect(page.locator("#groupMessages")).to_contain_text("Confirmed on backend.")
        assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
        _maybe_screenshot(page, "group-thread-mobile.png")
        page.click("#groupBackBtn")
        expect(page.locator("#groupView")).to_be_hidden()

        # Context menu on mobile remains clamped within the 390px viewport
        page.locator("#groupList .group-item", has_text="Backup Squad").click(button="right")
        mobile_menu = page.locator("#groupContextMenu")
        expect(mobile_menu).to_be_visible()
        mobile_box = mobile_menu.bounding_box()
        assert mobile_box and mobile_box["x"] >= 8 and mobile_box["x"] + mobile_box["width"] <= 382
        _maybe_screenshot(page, "group-context-menu-mobile.png")
        page.keyboard.press("Escape")
        expect(mobile_menu).to_be_hidden()

        # Archive Backup Squad via header delete button + confirm modal
        page.locator("#groupList .group-item", has_text="Backup Squad").click()
        page.click("#groupDeleteBtn")
        page.locator("button:has-text('Remove')").last.click()
        expect(page.locator("#groupView")).to_be_hidden()
        expect(page.locator("#groupList .group-item")).to_have_count(1)

        assert not failed_requests, f"Failed requests: {failed_requests}"
        assert not page_errors, f"Page errors: {page_errors}"
        assert not console_errors, f"Console errors: {console_errors}"
        browser.close()
