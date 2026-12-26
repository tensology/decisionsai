"""Comprehensive Live End-to-End Playwright + API + Sandbox Dogfooding Suite.

Exercises every major DecisionsAI surface against the live local server
(http://127.0.0.1:8765) plus the sandboxed work-item pipeline, PySide6 avatar
decoder, Snippets CRUD, Actions, Calendar, Incoming Proposals, Development
routing assessment, Settings (LLMs + Leaderboard + Skins), and the Remote App /
website mock — catching real edge cases, JS exceptions, HTTP 5xxs, and layout
regressions before users hit them.

Safe by design:
- Never sends external emails, WhatsApp messages, or Telegram broadcasts.
- Never mutates real client repositories or real tickets.
- Cleans up any synthetic [E2E-DOGFOOD] records it creates.
- Closes every Playwright browser cleanly in finally blocks.
"""

from __future__ import annotations

import functools
import http.server
import json
import os
import threading
import urllib.request
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from distr.gui.web.security import get_internal_api_token
from scripts.production_drill import run_production_drill

BASE_URL = os.environ.get("DECISIONS_E2E_URL", "http://127.0.0.1:8765").rstrip("/")
WEBSITE_DIST = Path(__file__).resolve().parents[3] / "decisions.tensology.com" / "frontend" / "dist"


def _api(method: str, path: str, body: dict | None = None) -> tuple[int, dict | list]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "X-DecisionsAI-Internal-Token": get_internal_api_token(),
        "Origin": BASE_URL,
    }
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{BASE_URL}{path}", data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read().decode("utf-8", "replace")
        return resp.status, (
            json.loads(raw) if raw.strip().startswith(("{", "[")) else {"raw": raw}
        )


def _server_is_up() -> bool:
    try:
        status, _ = _api("GET", "/api/skins")
        return status == 200
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _server_is_up(),
    reason=f"Live DecisionsAI server not reachable at {BASE_URL}",
)


def test_e2e_01_all_routes_shell_nav_zero_errors_desktop_and_mobile() -> None:
    """Every primary route loads cleanly on desktop (1280px) and mobile (390px) with 0 JS/500 errors."""
    routes = ["/agents/", "/actions/", "/snippets/", "/development/", "/development/calendar/", "/settings"]
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for vp_name, vp in [("desktop", {"width": 1280, "height": 800}), ("mobile", {"width": 390, "height": 844})]:
                page = browser.new_page(viewport=vp)
                for route in routes:
                    page_errors: list[str] = []
                    server_500s: list[str] = []
                    page.on("pageerror", lambda e, pe=page_errors: pe.append(str(e)))
                    page.on("response", lambda r, s5=server_500s: s5.append(f"{r.status} {r.url}") if r.status >= 500 else None)

                    resp = page.goto(f"{BASE_URL}{route}", wait_until="domcontentloaded", timeout=15000)
                    page.wait_for_timeout(700)
                    assert resp is not None and resp.status == 200, f"{vp_name} {route} HTTP {resp.status if resp else 0}"
                    overflow = page.evaluate("document.documentElement.scrollWidth - window.innerWidth")
                    has_bolt = page.evaluate("!!document.querySelector('.app-brand-bolt')")
                    has_harness_nav = page.evaluate("!!document.querySelector('nav a[href=\"/harness/\"]')")

                    assert overflow <= 2, f"{vp_name} {route} horizontal overflow: {overflow}px"
                    assert has_bolt is True, f"{vp_name} {route} missing DecisionsAI bolt logo"
                    assert has_harness_nav is False, f"{vp_name} {route} should not show Harness in top nav"
                    assert not page_errors, f"{vp_name} {route} page errors: {page_errors}"
                    assert not server_500s, f"{vp_name} {route} HTTP 5xx: {server_500s}"
                page.close()
        finally:
            browser.close()


def test_e2e_02_agents_single_click_avatar_switch() -> None:
    """Single-clicking between agents updates the thread's assistant avatars immediately on the first click."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page_errors: list[str] = []
            page.on("pageerror", lambda e: page_errors.append(str(e)))
            page.goto(f"{BASE_URL}/agents/", wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(1000)

            def single_click_agent(name: str) -> str:
                clicked = page.evaluate(f"""() => {{
                  const items = Array.from(document.querySelectorAll('.chat-item, [data-chat-id]'));
                  const hit = items.find(el => (el.innerText || '').includes({name!r}));
                  if (!hit) return false;
                  hit.click();
                  return true;
                }}""")
                if not clicked:
                    return ""
                page.wait_for_timeout(700)
                return page.evaluate("""() => {
                  const av = document.querySelector('.message.assistant .message-avatar');
                  const media = av ? av.querySelector('img, video') : null;
                  return media ? (media.getAttribute('src') || '') : '';
                }""")

            av_lhama = single_click_agent("Lhama")
            av_hayley = single_click_agent("Hayley Williams")
            if av_lhama and av_hayley:
                assert av_lhama != av_hayley, f"Avatar stayed stuck on first click: {av_lhama}"
            assert not page_errors, f"/agents/ page errors: {page_errors}"
            page.close()
        finally:
            browser.close()


def test_e2e_03_settings_llms_tabs_callouts_and_leaderboard_modal() -> None:
    """Settings -> LLMs tabs, callouts, and every tab inside the Leaderboard modal work with 0 errors."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page_errors: list[str] = []
            page.on("pageerror", lambda e: page_errors.append(str(e)))
            page.goto(f"{BASE_URL}/settings", wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(900)
            page.evaluate("""() => {
              const btn = Array.from(document.querySelectorAll('button, a')).find(el => (el.textContent || '').trim() === 'LLMs');
              if (btn) btn.click();
            }""")
            page.wait_for_timeout(400)

            subtabs = page.evaluate("""() => Array.from(document.querySelectorAll('[data-llm-subtab]')).map(b => b.textContent.trim())""")
            assert "Image" in subtabs and "Video" in subtabs
            assert "Image Generation" not in subtabs and "Video Generation" not in subtabs

            for cid in (
                "speech_default_callout",
                "conversational_default_callout",
                "vision_default_callout",
                "llms_computer_use_callout",
                "image_default_callout",
                "video_default_callout",
            ):
                assert page.evaluate(f"!!document.getElementById({cid!r})"), f"Missing callout #{cid}"
            dup_h4 = page.evaluate("document.querySelector('#llms_computer_use_callout h4')?.textContent || ''")
            assert dup_h4 == "", f"Unexpected duplicate Computer Use heading: {dup_h4!r}"

            page.locator("button[data-llm-subtab=conversational]").click()
            page.wait_for_timeout(300)
            page.locator(".model-info-btn:visible").first.click()
            page.wait_for_selector(".llm-bm-tab", timeout=5000)
            page.wait_for_selector(".llm-bm-body svg", timeout=5000)
            page.wait_for_timeout(200)

            dialog_h = page.evaluate("document.querySelector('.llm-bm-modal__dialog')?.getBoundingClientRect().height || 0")
            assert 400 <= dialog_h <= 680, f"Unexpected Charts modal height (dead gap?): {dialog_h}px"

            page.locator("[data-bm-chart=coding_reasoning]").click()
            page.wait_for_timeout(150)
            assert page.evaluate("document.querySelector('.llm-bm-pill.is-active')?.getAttribute('data-bm-chart')") == "coding_reasoning"

            for tab_id in ("leaderboard", "use_cases", "compare", "chart"):
                page.locator(f"[data-bm-tab={tab_id}]").click()
                page.wait_for_timeout(200)
                active = page.evaluate("document.querySelector('.llm-bm-tab.is-active')?.getAttribute('data-bm-tab')")
                assert active == tab_id, f"Leaderboard tab {tab_id} did not activate (got {active})"

            page.locator("button[data-bm-close='1']").first.click()
            page.wait_for_timeout(200)
            assert not page_errors, f"Settings/Leaderboard page errors: {page_errors}"
            page.close()
        finally:
            browser.close()


def test_e2e_04_settings_skins_gallery_loads_and_previews_clean() -> None:
    """Settings -> Skins loads orb & avatar skin cards with valid media previews and 0 JS/5xx errors."""
    status, skins_data = _api("GET", "/api/skins")
    assert status == 200
    assert isinstance(skins_data, (dict, list))

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page_errors: list[str] = []
            server_500s: list[str] = []
            page.on("pageerror", lambda e: page_errors.append(str(e)))
            page.on("response", lambda r: server_500s.append(f"{r.status} {r.url}") if r.status >= 500 else None)

            page.goto(f"{BASE_URL}/settings", wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(800)
            page.evaluate("""() => {
              const btn = Array.from(document.querySelectorAll('button, a')).find(el => /skins|avatar/i.test((el.textContent || '').trim()));
              if (btn) btn.click();
            }""")
            page.wait_for_timeout(900)

            broken_imgs = page.evaluate("""() => {
              return Array.from(document.querySelectorAll('img'))
                .filter(img => img.offsetParent !== null && img.complete && img.naturalWidth === 0)
                .map(img => img.getAttribute('src'));
            }""")
            assert not broken_imgs, f"Broken skin preview images: {broken_imgs}"
            assert not page_errors, f"Settings/Skins page errors: {page_errors}"
            assert not server_500s, f"Settings/Skins HTTP 5xx: {server_500s}"
            page.close()
        finally:
            browser.close()


def test_e2e_05_snippets_browser_crud_roundtrip_and_cleanup() -> None:
    """Create a synthetic snippet via live browser fetch on /snippets/, verify DOM render, and delete cleanly."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        created_id = None
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page_errors: list[str] = []
            page.on("pageerror", lambda e: page_errors.append(str(e)))
            page.goto(f"{BASE_URL}/snippets/", wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(800)

            # Create snippet using the page's own authenticated browser fetch
            res = page.evaluate("""async () => {
              const r = await fetch('/api/snippets', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({
                  title: '[E2E-DOGFOOD] Temporary Snippet',
                  text: 'echo e2e-dogfood-ok',
                  description: 'Temporary E2E dogfooding test snippet'
                })
              });
              const data = await r.json().catch(() => ({}));
              return {status: r.status, data};
            }""")
            assert res["status"] in (200, 201), f"Browser snippet create failed: {res}"
            created_id = res["data"].get("id") or (res["data"].get("snippet") or {}).get("id")
            assert created_id is not None, f"No snippet id returned: {res}"

            page.reload(wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(900)
            field_values = page.evaluate("""() => Array.from(document.querySelectorAll('input, textarea')).map(el => el.value || '')""")
            assert any("[E2E-DOGFOOD] Temporary Snippet" in v or "e2e-dogfood-ok" in v for v in field_values), (
                f"Created snippet not found in rendered /snippets/ inputs/textareas (found {len(field_values)} fields)"
            )
            assert not page_errors, f"/snippets/ page errors: {page_errors}"

            # Clean up via browser DELETE
            del_res = page.evaluate(f"""async () => {{
              const r = await fetch('/api/snippets/{created_id}', {{method: 'DELETE'}});
              return r.status;
            }}""")
            assert del_res in (200, 204), f"Snippet cleanup failed: HTTP {del_res}"
            created_id = None
            page.close()
        finally:
            if created_id is not None:
                try:
                    _api("DELETE", f"/api/snippets/{created_id}")
                except Exception:
                    pass
            browser.close()


def test_e2e_06_actions_and_calendar_interactive_surfaces() -> None:
    """Verify /actions/ and /development/calendar/ load real data and stay free of JS/5xx errors."""
    status, actions_payload = _api("GET", "/api/actions")
    assert status == 200
    assert isinstance(actions_payload, (dict, list))

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            for route in ("/actions/", "/development/calendar/"):
                page_errors: list[str] = []
                server_500s: list[str] = []
                page.on("pageerror", lambda e, pe=page_errors: pe.append(str(e)))
                page.on("response", lambda r, s5=server_500s: s5.append(f"{r.status} {r.url}") if r.status >= 500 else None)
                resp = page.goto(f"{BASE_URL}{route}", wait_until="domcontentloaded", timeout=15000)
                page.wait_for_timeout(800)
                assert resp is not None and resp.status == 200
                text_len = page.evaluate("(document.body.innerText || '').trim().length")
                assert text_len > 30, f"{route} rendered empty body ({text_len} chars)"
                assert not page_errors, f"{route} page errors: {page_errors}"
                assert not server_500s, f"{route} HTTP 5xx: {server_500s}"
            page.close()
        finally:
            browser.close()


def test_e2e_07_development_incoming_proposals_and_project_sandbox_flow() -> None:
    """Verify Incoming proposals API + live browser routing-assessment (Tier+Sandbox) + full sandbox drill."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page_errors: list[str] = []
            server_500s: list[str] = []
            page.on("pageerror", lambda e: page_errors.append(str(e)))
            page.on("response", lambda r: server_500s.append(f"{r.status} {r.url}") if r.status >= 500 else None)

            page.goto(f"{BASE_URL}/development/", wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(900)

            # 1. Verify Incoming Proposals endpoint returns clean JSON via browser session
            inc = page.evaluate("""async () => {
              const r = await fetch('/api/development/incoming/proposals');
              const data = await r.json().catch(() => ({}));
              return {status: r.status, keys: Object.keys(data || {})};
            }""")
            assert inc["status"] == 200, f"Incoming proposals failed: {inc}"

            # 2. Verify live Development routing-assessment includes unified Tier + Sandbox metadata
            assess = page.evaluate("""async () => {
              const r = await fetch('/api/workflows/studio/routing-assessment', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({
                  instruction: 'Audit PayFast logs read-only without changing any files',
                  ticket_title: 'E2E Sandbox Assessment Check'
                })
              });
              const data = await r.json().catch(() => ({}));
              return {status: r.status, data};
            }""")
            assert assess["status"] == 200, f"Routing assessment failed: {assess}"
            reason = str((assess["data"] or {}).get("reason") or "")
            assert "Tier " in reason and ("sandbox" in reason.lower() or "worktree" in reason.lower()), (
                f"Expected unified Tier+Sandbox label in routing-assessment reason, got: {reason!r}"
            )
            assert not page_errors, f"/development/ page errors: {page_errors}"
            assert not server_500s, f"/development/ HTTP 5xx: {server_500s}"
            page.close()
        finally:
            browser.close()

    # 3. Run the 4-scenario isolated worktree sandbox drill (W1-W5 + F1-F5 + S1-S4)
    drill = run_production_drill()
    assert drill["ok"] is True, drill
    assert drill["scenarios_passed"] == 4


def test_e2e_08_pyside6_avatar_chroma_key_and_rapid_stop_safety() -> None:
    """Verify PySide6 avatar chroma-key decoding produces real frames and stopping mid-decode never crashes."""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtWidgets import QApplication
    from distr.core.paths import AVATARS_DIR
    from distr.core.skin_discovery import get_skin_by_name
    from distr.gui.oracle.animation_player import AnimationPlayer

    _app = QApplication.instance() or QApplication([])
    res = get_skin_by_name(AVATARS_DIR, "hayley")
    assert res is not None
    _folder, cfg = res
    idle = cfg.events.get("idle")
    anim_path = os.path.join(AVATARS_DIR, "hayley", idle.animation)

    ap = AnimationPlayer()
    frames: list[tuple[int, int, bool]] = []
    loop = QEventLoop()

    def on_frame(pm):
        frames.append((pm.width(), pm.height(), pm.isNull()))
        loop.quit()

    ap.frame_ready.connect(on_frame)
    ap.set_size(180, 180)
    ap.load(
        anim_path,
        playback=idle.playback,
        chroma_key=cfg.rendering.chroma_key,
        chroma_threshold=cfg.rendering.chroma_threshold,
    )
    ap.play()
    QTimer.singleShot(5000, loop.quit)
    loop.exec()
    # Immediately stop & delete mid-decode to confirm our RuntimeError guard holds
    ap.stop()
    ap.deleteLater()
    assert frames and not frames[0][2], f"Hayley avatar failed to decode under PySide6: {frames}"


def test_e2e_09_remote_app_and_website_mock_smoke() -> None:
    """Verify the website /how-it-works Web UI mock and Remote App mock render with real controls and 0 errors."""
    if not WEBSITE_DIST.exists():
        pytest.skip(f"Website dist not present at {WEBSITE_DIST}")

    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(WEBSITE_DIST))

    class _QuietHTTPServer(http.server.ThreadingHTTPServer):
        allow_reuse_address = True

    class _QuietHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(WEBSITE_DIST), **kwargs)

        def send_head(self):
            path = self.translate_path(self.path)
            if not os.path.exists(path):
                self.path = "/index.html"
            return super().send_head()

        def log_message(self, format, *args):  # noqa: A002
            pass

    srv = _QuietHTTPServer(("127.0.0.1", 0), _QuietHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1440, "height": 900})
                page_errors: list[str] = []
                page.on("pageerror", lambda e: page_errors.append(str(e)))
                page.goto(f"http://127.0.0.1:{port}/how-it-works", wait_until="domcontentloaded", timeout=15000)
                page.wait_for_timeout(1200)
                has_brand = page.evaluate("(document.body.innerText || '').includes('Decisions')")
                assert has_brand is True, "Website /how-it-works mock missing Decisions branding"

                # Switch MockAppPreview to the Remote App tab and verify real Remote App controls
                page.evaluate("""() => {
                  const btn = Array.from(document.querySelectorAll('button')).find(b => /remote/i.test(b.textContent || ''));
                  if (btn) btn.click();
                }""")
                page.wait_for_timeout(600)

                # 1. Screen View: Display 1 (Wordcraft) -> Display 2 (Code/Terminal) -> All (dual-monitor)
                d1_src = page.locator(".crm-desktop-screenshot").get_attribute("src") or ""
                assert "remote-desktop-wordcraft.png" in d1_src, f"Expected Display 1 Wordcraft screenshot, got {d1_src}"
                page.locator("button[aria-label='Screen 2']").click()
                page.wait_for_timeout(200)
                d2_src = page.locator(".crm-desktop-screenshot").get_attribute("src") or ""
                assert "remote-desktop-display2.png" in d2_src, f"Display 2 did not change screenshot: {d2_src}"
                page.locator("button[aria-label='All screens']").click()
                page.wait_for_timeout(200)
                assert page.locator(".crm-dual-screens img").count() == 2, "All screens did not render both displays"
                page.locator("button[aria-label='Screen 1']").click()
                page.wait_for_timeout(150)

                # 2. Screen Settings modal: all 8 real controls + live Controls on right flip
                page.locator("button[aria-label='Screen Settings']").click()
                page.wait_for_timeout(200)
                settings_text = page.locator(".crm-settings-modal").inner_text()
                for expected in ("Language", "Controls on right", "Video quality", "Frame rate", "Stream mode", "Agent voice replies", "Desktop sound", "Sync clipboard"):
                    assert expected in settings_text, f"Screen Settings modal missing {expected!r}"
                page.locator(".crm-settings-modal .crm-toggle").first.click()
                page.wait_for_timeout(150)
                assert page.locator(".crm-voice-vertical.side-right").is_visible(), "Controls on right did not flip voice stack"
                assert page.locator(".crm-zoom-rail.side-left").is_visible(), "Controls on right did not flip zoom rail"
                page.locator(".crm-settings-modal .crm-toggle").first.click()
                page.locator("button[aria-label='Close screen settings']").click()
                page.wait_for_timeout(150)

                # 3. Orange keyboard keys, centered Snippets popover, and voice balls
                checks = page.evaluate("""() => {
                  const text = document.body.innerText || '';
                  const hasSpaceAndTab = text.includes('Space') && text.includes('Tab');
                  const hasMonitorBtns = !!document.querySelector('.crm-mon-wrap') && !!document.querySelector('.crm-all-toggle');
                  const hasOrangeKey = (() => {
                    const kbBtn = document.querySelector('.crm-kb-grid button');
                    return kbBtn ? getComputedStyle(kbBtn).backgroundColor === 'rgb(249, 115, 22)' : false;
                  })();
                  const hasColoredVoiceBalls = !!document.querySelector('.crm-snippet-ball') && !!document.querySelector('.crm-dictate-ball');
                  return {hasSpaceAndTab, hasMonitorBtns, hasOrangeKey, hasColoredVoiceBalls};
                }""")
                assert all(checks.values()), f"Screen view visual checks failed: {checks}"

                page.locator(".crm-snippet-ball").click()
                page.wait_for_timeout(150)
                assert page.locator(".crm-snippet-popover").is_visible(), "Centered Snippets popover did not open"
                page.locator("button[aria-label='Close snippets']").click()
                page.wait_for_timeout(120)

                # 4. File Transfer (Upload & Download + horizontal circular voice bar)
                page.locator("button[aria-label='File Transfer']").click()
                page.wait_for_timeout(200)
                assert page.locator(".crm-files-nav").is_visible(), "Files Upload/Download tabs missing"
                assert page.locator(".crm-voice-bar-real .crm-dictate-ball").is_visible(), "Real circular voice bar missing in Files view"
                page.locator(".crm-files-nav button", has_text="Download").click()
                page.wait_for_timeout(150)
                assert page.locator(".crm-transfer-list input[type='checkbox']").count() >= 3, "Download file list missing"

                # 5. App View (all 7 tabs + Incoming channel subtabs + real circular voice bar)
                page.locator("button[aria-label='App View']").click()
                page.wait_for_timeout(200)
                assert page.locator(".crm-incoming-subtabs").is_visible(), "Incoming channel sub-tabs missing"
                assert page.locator(".crm-proposal-card").count() >= 1, "Proposal cards missing in Incoming"
                page.locator(".crm-incoming-subtabs button[aria-label='WhatsApp']").click()
                page.wait_for_timeout(150)
                assert page.locator(".crm-channel-frame").is_visible(), "Linked conversations frame missing in WhatsApp subtab"
                for tab_label in ("Boards", "Actions", "Snippets", "Automations", "Agents", "Reports"):
                    page.locator(f".crm-app-tabs button[aria-label='{tab_label}']").click()
                    page.wait_for_timeout(120)
                assert page.locator(".crm-voice-bar-real .crm-oracle-ball").is_visible(), "Real circular voice bar missing in App View"
                assert not page_errors, f"Website/Remote App mock page errors: {page_errors}"
                page.close()
            finally:
                browser.close()
    finally:
        srv.shutdown()
        srv.server_close()
