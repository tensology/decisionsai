"""Playwright E2E + visual verification for Wave 1: Unified Diff Studio & Keyed DOM Patcher."""
from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

from tests.ui.test_development_harness_playwright import _install_api

pytestmark = pytest.mark.e2e_playwright
ROOT = Path(__file__).resolve().parents[2]
ARTIFACT_DIR = Path(
    os.environ.get(
        "WAVE1_SCREENSHOT_DIR",
        "/Users/demo/.gemini/antigravity/brain/0bceb6e1-bf57-412f-aca3-07969d201cfc",
    )
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture(scope="module")
def fixture_url():
    import threading
    import uvicorn
    from tests.ui.development_fixture_server import app as fixture_app, templates as fixture_templates

    fixture_templates.env.globals.setdefault("static_v", lambda _path="": "fixture")

    port = _free_port()
    config = uvicorn.Config(fixture_app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                break
        except OSError:
            time.sleep(0.05)
    try:
        yield url
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def _sample_change_review():
    return {
        "files": [
            {"path": "distr/core/service.py", "status": "M", "additions": 2, "deletions": 2, "reversible": True},
            {"path": "distr/gui/app.js", "status": "M", "additions": 1, "deletions": 1, "reversible": True},
        ],
        "additions": 3,
        "deletions": 3,
        "reversible": True,
        "undone": False,
        "diff": "--- a/distr/core/service.py\n+++ b/distr/core/service.py\n@@ -10,4 +10,4 @@\n-def fetch_items(limit=10):\n+def fetch_items(limit=25, cached=True):\n",
        "review_files": [
            {
                "path": "distr/core/service.py",
                "status": "M",
                "language": "python",
                "additions": 2,
                "deletions": 2,
                "binary": False,
                "diff": "--- a/distr/core/service.py\n+++ b/distr/core/service.py\n@@ -10,4 +10,4 @@\n-def fetch_items(limit=10):\n+def fetch_items(limit=25, cached=True):\n",
                "hunks": [
                    {
                        "header": "@@ -10,4 +10,4 @@ def fetch_items",
                        "old_start": 10,
                        "new_start": 10,
                        "lines": [
                            {"kind": "context", "old_line": 10, "new_line": 10, "content": "# Fetch project items"},
                            {"kind": "deletion", "old_line": 11, "new_line": None, "content": 'def fetch_items(limit=10):'},
                            {"kind": "addition", "old_line": None, "new_line": 11, "content": 'def fetch_items(limit=25, cached=True):'},
                            {"kind": "deletion", "old_line": 12, "new_line": None, "content": '    return query("items", limit=limit)'},
                            {"kind": "addition", "old_line": None, "new_line": 12, "content": '    return query("items", limit=limit, cached=cached)'},
                            {"kind": "context", "old_line": 13, "new_line": 13, "content": ""},
                        ],
                    }
                ],
            },
            {
                "path": "distr/gui/app.js",
                "status": "M",
                "language": "javascript",
                "additions": 1,
                "deletions": 1,
                "binary": False,
                "diff": "--- a/distr/gui/app.js\n+++ b/distr/gui/app.js\n@@ -1,2 +1,2 @@\n-const timeout = 5000;\n+const timeout = 1200;\n",
                "hunks": [
                    {
                        "header": "@@ -1,2 +1,2 @@",
                        "old_start": 1,
                        "new_start": 1,
                        "lines": [
                            {"kind": "deletion", "old_line": 1, "new_line": None, "content": "const timeout = 5000;"},
                            {"kind": "addition", "old_line": None, "new_line": 1, "content": "const timeout = 1200;"},
                        ],
                    }
                ],
            },
        ],
    }


def test_unified_diff_studio_and_dom_patch_playwright(page: Page, fixture_url: str):
    requests = []
    _install_api(page, requests, terminal_session=False)
    review_payload = _sample_change_review()

    def handle_diff_routes(route):
        req = route.request
        path = req.url.split("?")[0]
        if path.endswith("/execution/changes"):
            route.fulfill(json=review_payload)
        elif path.endswith("/execution/changes/comment"):
            body = req.post_data_json or {}
            comments = body.get("comments") or []
            lines = [f"- `{c.get('path')}:{c.get('start_line')}`: {c.get('comment')}" for c in comments]
            route.fulfill(json={"ok": True, "prompt": "Please address these inline diff review comments:\n\n" + "\n".join(lines), "count": len(lines)})
        elif path.endswith("/execution"):
            route.fulfill(json={
                "direct": True,
                "status": "completed",
                "changes": {
                    "files": review_payload["files"],
                    "additions": 3,
                    "deletions": 3,
                    "reversible": True,
                    "undone": False,
                },
            })
        else:
            route.fallback()

    page.route("**/api/workflows/studio/tasks/*/execution**", handle_diff_routes)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{fixture_url}/development/")
    page.wait_for_selector("#studio-shell")

    # Open the first thread in the sidebar or click the Review button in Overview
    page.wait_for_selector("#thread-sticky-info", state="attached")
    # Trigger a thread load via sidebar if needed
    first_thread = page.locator(".thread-item").first
    if first_thread.count():
        first_thread.click()
        page.wait_for_timeout(400)

    # Verify dom-patch.js preserves live <video> element across sibling DOM updates
    video_preserved = page.evaluate("""async () => {
        const { patchChildren } = await import('/static/development/shell/dom-patch.js?v=test');
        const host = document.createElement('div');
        host.innerHTML = '<div data-patch-key="m1"><video src="/static/demo.mp4"></video><p>v1</p></div>';
        const beforeVideo = host.querySelector('video');
        patchChildren(host, '<div data-patch-key="m1"><video src="/static/demo.mp4"></video><p>v2 updated</p></div>');
        const afterVideo = host.querySelector('video');
        return beforeVideo === afterVideo && host.querySelector('p').textContent === 'v2 updated';
    }""")
    assert video_preserved is True

    # Open Diff Studio drawer from Overview Review button
    review_btn = page.locator('[data-overview-action="review"]').first
    expect(review_btn).to_be_visible()
    review_btn.click()
    page.wait_for_selector(".diff-drawer", state="visible")

    # Assert normalized add/del coloring, syntax tokens, and intra-line word diff marks
    expect(page.locator(".diff-drawer-line.add").first).to_be_visible()
    expect(page.locator(".diff-drawer-line.del").first).to_be_visible()
    expect(page.locator(".diff-drawer .syn-kw").first).to_be_visible()
    expect(page.locator(".diff-drawer mark.diff-word-add").first).to_be_visible()
    expect(page.locator(".diff-drawer mark.diff-word-del").first).to_be_visible()

    # Screenshot 1: Unified Diff Studio at 1440px
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(ARTIFACT_DIR / "wave1_diff_unified_1440.png"))

    # Press 'j' to highlight first hunk, then 's' to switch to Split view at 1280px
    page.keyboard.press("j")
    expect(page.locator(".diff-drawer-hunk.active-hunk")).to_have_count(1)
    page.set_viewport_size({"width": 1280, "height": 840})
    page.keyboard.press("s")
    expect(page.locator(".diff-split-row").first).to_be_visible()
    page.screenshot(path=str(ARTIFACT_DIR / "wave1_diff_split_1280.png"))

    # Switch back to unified at 1440px, open inline comment on line 11, and send to agent composer
    page.set_viewport_size({"width": 1440, "height": 900})
    page.keyboard.press("u")
    page.locator(".diff-line-comment-trigger").first.click(force=True)
    expect(page.locator("[data-diff-comment-form]")).to_be_visible()
    page.locator("[data-diff-comment-form] textarea").fill("Keep limit default at 20 instead of 25")
    page.screenshot(path=str(ARTIFACT_DIR / "wave1_diff_inline_comment_1440.png"))
    page.locator('[data-diff-comment-form] button[type="submit"]').click()

    # Drawer closes and prompt is populated into #task-prompt
    expect(page.locator("#thread-diff-drawer-backdrop")).to_have_class("diff-drawer-backdrop hidden")
    expect(page.locator("#task-prompt")).to_have_value(re.compile("Keep limit default at 20 instead of 25"))

    # Tablet 768px and Mobile 390px responsive checks with drawer open
    page.set_viewport_size({"width": 768, "height": 900})
    expand_btn = page.locator("[data-overview-expand]").first
    if expand_btn.count() and expand_btn.is_visible():
        expand_btn.click()
    page.locator('[data-overview-action="review"]').first.click()
    expect(page.locator(".diff-drawer")).to_be_visible()
    page.screenshot(path=str(ARTIFACT_DIR / "wave1_diff_tablet_768.png"))

    page.set_viewport_size({"width": 390, "height": 844})
    expect(page.locator(".diff-drawer")).to_be_visible()
    # Verify header title and controls do not overlap on mobile
    no_overlap = page.evaluate("""() => {
        const title = document.querySelector('.diff-drawer-title')?.getBoundingClientRect();
        const controls = document.querySelector('.diff-drawer-controls')?.getBoundingClientRect();
        if (!title || !controls) return false;
        return title.bottom <= controls.top + 2 || title.right <= controls.left + 2;
    }""")
    assert no_overlap is True
    page.screenshot(path=str(ARTIFACT_DIR / "wave1_diff_mobile_390.png"))


def test_wave2_cmd_p_file_peek_and_ctrl_backtick_terminal_drawer(page: Page, fixture_url: str):
    requests = []
    _install_api(page, requests, terminal_session=True)

    def handle_wave2_routes(route):
        req = route.request
        path = req.url.split("?")[0]
        if path.endswith("/files/search"):
            route.fulfill(json={
                "project_id": 7,
                "root": "/tmp/fixture",
                "files": [
                    {"path": "distr/core/service.py", "name": "service.py", "dir": "distr/core"},
                    {"path": "distr/gui/app.js", "name": "app.js", "dir": "distr/gui"},
                ],
            })
        elif path.endswith("/files/read"):
            route.fulfill(json={
                "path": "distr/core/service.py",
                "language": "python",
                "binary": False,
                "total_lines": 5,
                "start_line": 1,
                "focus_line": 3,
                "lines": [
                    "# Service module",
                    "def fetch_items(limit=25):",
                    '    return query("items", limit=limit)',
                    "",
                    "# End of file",
                ],
                "truncated": False,
            })
        elif path.endswith("/execution"):
            route.fulfill(json={
                "direct": True,
                "status": "running",
                "runtime_snapshot": {"urls": ["http://127.0.0.1:8765"]},
                "changes": {"files": [], "additions": 0, "deletions": 0},
            })
        else:
            route.fallback()

    page.route("**/api/projects/*/files/**", handle_wave2_routes)
    page.route("**/api/workflows/studio/tasks/*/execution", handle_wave2_routes)
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"{fixture_url}/development/")
    page.wait_for_selector("#studio-shell")
    first_thread = page.locator(".thread-item").first
    if first_thread.count():
        first_thread.click()
        page.wait_for_timeout(300)

    # 1. Verify Live Overview port pill renders
    expect(page.locator(".overview-port-pill").first).to_be_visible()

    # 2. Press Ctrl+` to slide up the bottom terminal drawer
    page.keyboard.press("Control+`")
    expect(page.locator("#studio-terminal-drawer")).to_be_visible()
    page.screenshot(path=str(ARTIFACT_DIR / "wave2_terminal_drawer_1440.png"))

    # Close terminal drawer with Ctrl+`
    page.keyboard.press("Control+`")
    expect(page.locator("#studio-terminal-drawer")).to_be_hidden()

    # 3. Press Ctrl+P to open File Quick-Open, pick service.py, verify syntax-highlighted File Peek
    page.keyboard.press("Control+p")
    expect(page.locator("#studio-command-palette")).to_be_visible()
    expect(page.locator(".studio-cmdk-row").first).to_be_visible()
    page.keyboard.press("Enter")
    expect(page.locator(".file-peek-drawer")).to_be_visible()
    expect(page.locator(".file-peek-line.focused")).to_have_count(1)
    expect(page.locator(".file-peek-drawer .syn-kw").first).to_be_visible()
    page.screenshot(path=str(ARTIFACT_DIR / "wave2_file_peek_1440.png"))

    # 4. Mobile 390px check for terminal drawer
    page.keyboard.press("Escape")
    page.set_viewport_size({"width": 390, "height": 844})
    page.keyboard.press("Control+`")
    expect(page.locator("#studio-terminal-drawer")).to_be_visible()
    page.screenshot(path=str(ARTIFACT_DIR / "wave2_terminal_drawer_mobile_390.png"))
