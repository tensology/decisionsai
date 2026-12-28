"""Playwright verification for Development Threads inline color-coded diffs,
vertical tree rail activity groups, parsed test pills, inspector syntax highlighting,
and sticky live-goal pill (desktop 1280x800 + mobile 390x844).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.ui.test_development_harness_playwright import URL

pytestmark = pytest.mark.e2e_playwright

ARTIFACT_DIR = Path(
    "/Users/paul/.gemini/antigravity/brain/ef8edb30-6178-49bd-a422-572ec787fe79/scratch/dev_ui_verify"
)


SAMPLE_REVIEW = {
    "additions": 4,
    "deletions": 2,
    "reversible": True,
    "review_files": [
        {
            "path": "distr/core/agent/loop_guard.py",
            "status": "M",
            "additions": 4,
            "deletions": 2,
            "language": "python",
            "hunks": [
                {
                    "header": "@@ -92,6 +92,8 @@ class ReadLoopGuard:",
                    "lines": [
                        {"kind": "context", "old_line": 92, "new_line": 92, "content": "    @classmethod"},
                        {"kind": "context", "old_line": 93, "new_line": 93, "content": "    def for_chat(cls) -> 'ReadLoopGuard':"},
                        {"kind": "deletion", "old_line": 94, "new_line": None, "content": "        return cls(nudge_at=8, stop_at=12)"},
                        {"kind": "addition", "old_line": None, "new_line": 94, "content": "        return cls(nudge_at=8, stop_at=12, no_gain_stop_at=2, silent_budget_sec=10.0)"},
                        {"kind": "addition", "old_line": None, "new_line": 95, "content": "    # Entropy guard stops zero-information loops immediately"},
                    ],
                }
            ],
        }
    ],
}


@pytest.mark.parametrize("width,height", [(1280, 800), (390, 844)])
def test_inline_diff_tree_rail_inspector_and_sticky_pill(page, width, height):
    base = URL.split("/development/")[0]
    page.set_viewport_size({"width": width, "height": height})
    page.goto(base + "/robots.txt")
    page.set_content(
        f"""
        <link rel="stylesheet" href="{base}/static/development/shell.css">
        <link rel="stylesheet" href="{base}/static/development/threads/styles.css">
        <style>
          body {{ margin: 0; padding: 16px; background: var(--studio-bg, #0d1642); color: var(--studio-text, #ececf1); font-family: var(--studio-sans); }}
          #studio-shell {{ display: block !important; width: 100% !important; max-width: 100% !important; min-width: 0 !important; }}
          .verify-grid {{ display: grid; grid-template-columns: { 'minmax(0, 1fr) 380px' if width >= 1000 else 'minmax(0, 1fr)' }; gap: 16px; max-width: 1240px; margin: 0 auto; }}
          #conversation, #inspector-panel, #inspector-content {{ min-width: 0; max-width: 100%; box-sizing: border-box; }}
          #conversation, #inspector-content {{ background: var(--studio-panel, #1b2140); border: 1px solid var(--studio-line-soft, rgba(255,255,255,.1)); border-radius: 12px; padding: 14px; }}
        </style>
        <div id="studio-shell">
          <div id="studio-empty"></div>
          <div class="verify-grid">
            <main id="conversation"><div id="message-list"></div><textarea id="task-prompt" style="width:100%;box-sizing:border-box;margin-top:10px;background:#0d1642;color:#ececf1;border:1px solid rgba(255,255,255,.15);border-radius:8px;padding:6px 8px;" rows="2" placeholder="Composer"></textarea></main>
            <aside id="inspector-panel"><div id="inspector-content"></div></aside>
          </div>
        </div>
        """
    )

    page.evaluate(
        """async (sampleReview) => {
            const { createThreadsTranscript } = await import('/static/development/threads/transcript/index.js?v=20261228-verify');
            const { createThreadsInspector } = await import('/static/development/threads/inspector/index.js?v=20261228-verify');
            const esc = (v) => String(v == null ? '' : v)
                .replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;');
            window.__openedStudioPaths = [];
            const context = {
                currentChat: {
                    id: 42,
                    messages: [
                        { role: 'user', chat_row_id: 1, content: 'Implement Phase 1 Entropy Guard and verify tests.' },
                        { role: 'assistant', chat_row_id: 2, content: 'Implemented Entropy Guard and 10-second silent budget. All 91 tests pass.' },
                    ],
                    turns: [
                        {
                            turn_id: 2,
                            chat_row_id: 2,
                            status: 'completed',
                            events: [
                                {
                                    event_id: 'ev-cmd-1',
                                    event_type: 'tool_completed',
                                    status: 'completed',
                                    title: 'Ran command',
                                    summary: 'git status -sb',
                                    detail: '## main',
                                    metadata: { tool_name: 'bash', command: 'git status -sb' },
                                },
                                {
                                    event_id: 'ev-cmd-2',
                                    event_type: 'tool_completed',
                                    status: 'completed',
                                    title: 'Ran command',
                                    summary: 'rg ReadLoopGuard distr/core/',
                                    detail: 'distr/core/agent/loop_guard.py:80',
                                    metadata: { tool_name: 'bash', command: 'rg ReadLoopGuard distr/core/' },
                                },
                                {
                                    event_id: 'ev-edit',
                                    event_type: 'tool_completed',
                                    status: 'completed',
                                    title: 'Edit',
                                    summary: 'Updated loop_guard.py',
                                    metadata: {
                                        tool_name: 'edit',
                                        files: [{ path: 'distr/core/agent/loop_guard.py', additions: 4, deletions: 2 }],
                                    },
                                },
                                {
                                    event_id: 'ev-test',
                                    event_type: 'tool_completed',
                                    status: 'completed',
                                    title: 'Pytest',
                                    summary: '91 passed in 12.75s',
                                    detail: '91 passed in 12.75s',
                                    metadata: {
                                        tool_name: 'run_command',
                                        command: 'pytest tests/core/agent/ -q',
                                        screenshots: [
                                            { url: 'data:image/svg+xml;utf8,<svg xmlns="http://www.w3.org/2000/svg" width="60" height="40"><rect width="60" height="40" fill="%2322c55e"/></svg>', label: 'Desktop QA' }
                                        ],
                                    },
                                },
                                {
                                    event_id: 'ev-push',
                                    event_type: 'tool_completed',
                                    status: 'completed',
                                    title: 'Ran command',
                                    summary: 'git push origin main',
                                    detail: 'Everything up-to-date',
                                    metadata: { tool_name: 'bash', command: 'git push origin main' },
                                },
                            ],
                        },
                    ],
                    active_turn: {
                        turn_id: 102,
                        started_at: new Date(Date.now() - 42000).toISOString(),
                        events: [
                            {
                                event_id: 'ev-live',
                                event_type: 'tool_started',
                                status: 'running',
                                title: 'Running verification',
                                summary: 'Checking Phase 8 verification',
                                metadata: { tool_name: 'run_command', command: 'pytest -q' },
                            },
                        ],
                    },
                },
                currentRun: {
                    status: 'running',
                    direct: true,
                    can_stop: true,
                    started_at: new Date(Date.now() - 42000).toISOString(),
                    changes: { files: [{ path: 'distr/core/agent/loop_guard.py', additions: 4, deletions: 2 }] },
                },
                changeReview: sampleReview,
                selectedChangePath: 'distr/core/agent/loop_guard.py',
                automations: [],
                currentTab: 'changes',
            };
            const actions = {
                escapeHtml: esc,
                formatSeconds: (s) => `${s}s`,
                formatDateTime: (s) => String(s || ''),
                statusLabel: (s) => String(s || ''),
                gitStatusEntries: () => [],
                bindConversationActions: () => {},
                isActiveAgentRun: () => true,
                openDiffDrawer: (path) => { window.__openedStudioPaths.push(path); },
                copyText: () => {},
                closeInspector: () => {},
            };
            const el = (id) => document.getElementById(id);
            const transcript = createThreadsTranscript({ context, actions, el });
            transcript.renderConversation(context.currentChat);
            const inspector = createThreadsInspector({ context, actions, el });
            inspector.renderInspector();
        }""",
        SAMPLE_REVIEW,
    )

    # 1. Completed activity disclosure has step count + vertical tree rail + semantic phase cluster
    disclosure = page.locator(".turn-activity-timeline")
    expect(disclosure).to_be_visible()
    expect(disclosure.locator(":scope > summary .turn-activity-count")).to_contain_text("5 steps")
    disclosure.locator(":scope > summary").click()
    expect(disclosure.locator(".turn-tree-rail").first).to_be_visible()
    cluster = disclosure.locator(".turn-phase-cluster")
    expect(cluster).to_be_visible()
    expect(cluster.locator(":scope > summary")).to_contain_text("Running commands")
    expect(cluster.locator(":scope > summary")).to_contain_text("2 steps")
    cluster.locator(":scope > summary").click()
    expect(cluster).to_have_attribute("open", "")

    # 1b. Turn Changes strip computes +4 -2 totals and opens inline diff
    expect(page.locator(".turn-changes-head")).to_contain_text("+4")
    expect(page.locator(".turn-changes-head")).to_contain_text("-2")

    # 2. Test summary pill, visual receipt strip, and blast-radius safety pill render cleanly
    expect(disclosure.locator(".test-pill.is-pass")).to_contain_text("91 passed · 12.75s")
    expect(disclosure.locator(".safety-pill")).to_contain_text("git push")
    expect(disclosure.locator(".visual-receipt-thumb")).to_be_visible()

    # 3. Clicking the edited file chip expands the syntax-highlighted, color-coded inline diff
    file_btn = disclosure.locator('[data-inline-diff-toggle="distr/core/agent/loop_guard.py"]')
    expect(file_btn).to_be_visible()
    file_btn.click()

    inline_panel = disclosure.locator(".inline-diff-panel.code-diff-surface")
    expect(inline_panel).to_be_visible()
    expect(inline_panel.locator(".inline-diff-line.add")).to_have_count(2)
    expect(inline_panel.locator(".inline-diff-line.del")).to_have_count(1)
    expect(inline_panel.locator(".syn-kw").first).to_be_visible()
    expect(inline_panel.locator(".diff-word-add").first).to_be_visible()

    # 3b. Clicking line number 94 opens inline comment form and queues note into #task-prompt
    inline_panel.locator('[data-inline-comment-trigger][data-comment-line="94"]').first.click()
    comment_form = inline_panel.locator(".inline-comment-row")
    expect(comment_form).to_be_visible()
    comment_form.locator("input").fill("Make silent budget configurable")
    comment_form.locator('button[type="submit"]').click()
    expect(page.locator("#task-prompt")).to_have_value(
        "On `distr/core/agent/loop_guard.py:94`: Make silent budget configurable"
    )
    page.locator("#task-prompt").blur()

    # Clicking "Open in Diff Studio" calls actions.openDiffDrawer with the file path
    inline_panel.locator("[data-open-diff-drawer]").click()
    assert page.evaluate("window.__openedStudioPaths") == ["distr/core/agent/loop_guard.py"]

    # 4. Inspector diff surface also renders syntax-highlighted + word-diffed code
    inspector_diff = page.locator("#inspector-content .change-file-review.code-diff-surface")
    expect(inspector_diff).to_be_visible()
    expect(inspector_diff.locator(".syn-kw").first).to_be_visible()
    expect(inspector_diff.locator(".diff-word-add").first).to_be_visible()

    # 5. Sticky live-goal pill is visible with timer, Jump, Diff, and Stop controls
    pill = page.locator(".sticky-goal-pill")
    expect(pill).to_be_visible()
    expect(pill.locator(".sticky-goal-timer")).to_be_visible()
    expect(pill.locator("[data-sticky-jump-live]")).to_be_visible()
    expect(pill.locator("[data-stop-proactive-turn]")).to_be_visible()

    # 5b. Keyboard shortcut 'd' opens Diff Studio
    page.keyboard.press("d")
    assert page.evaluate("window.__openedStudioPaths.at(-1)") == ""

    # 6. No horizontal overflow at desktop or mobile
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    # Capture readable visual verification screenshots
    ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(ARTIFACT_DIR / f"dev-ui-{width}x{height}.png"), full_page=True)
