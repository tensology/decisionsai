"""Phase 3 browser probe: keyed DOM patch metrics + bounded Incoming list."""
from __future__ import annotations

import pytest
from playwright.sync_api import expect

from tests.ui.test_development_harness_playwright import _install_api
from tests.ui.test_incoming_whatsapp_drafts_url import fixture_base  # noqa: F401

pytestmark = pytest.mark.e2e_playwright


def _rows(n=120):
    return [{
        'key': f'whatsapp:thread-{i}@s.whatsapp.net', 'database_id': i + 1, 'source': 'whatsapp',
        'source_thread_id': f'thread-{i}@s.whatsapp.net', 'source_message_id': f'm-{i}',
        'conversation_label': f'Person {i:03d}', 'chat_type': 'private',
        'sender': f'Person {i:03d}', 'text': f'Message {i}', 'from_me': False,
        'created_at': f'2026-12-24T09:{i % 60:02d}:00Z',
    } for i in range(n)]


def test_incoming_uses_keyed_dom_patch_and_bounds_long_lists(page, fixture_base):
    page.set_viewport_size({'width': 1280, 'height': 900})
    _install_api(page, [])
    rows = _rows(120)
    page.route('**/api/workflows/studio/incoming?*', lambda route: route.fulfill(json={
        'items': rows, 'links': [], 'channels': {},
    }))
    page.route('**/api/workflows/studio/incoming/proposals?*', lambda route: route.fulfill(json={'proposals': []}))
    page.route('**/api/workflows/studio/incoming/whatsapp/history?*', lambda route: route.fulfill(json={'items': [], 'has_older': False}))
    page.route('**/api/workflows/studio/incoming/source-replies?*', lambda route: route.fulfill(json={'drafts': []}))
    page.goto(f'{fixture_base}/development/incoming/?folder=whatsapp')
    expect(page.locator('#incoming-panel-whatsapp')).to_be_visible()
    rows_locator = page.locator('#incoming-whatsapp-list-content [data-incoming-conversation]')
    expect(rows_locator).to_have_count(80)
    show_more = page.locator('[data-incoming-show-more="whatsapp"]')
    expect(show_more).to_be_visible()
    first_snapshot = page.evaluate('window.DecisionsRenderMetrics.snapshot()')
    component = first_snapshot['components']['incoming.workspace']
    assert component['renders'] >= 1 and component['patches'] >= 1
    assert component['fullWrites'] == 0
    first_patches = component['patches']

    first_row = page.locator(f'[data-incoming-conversation="{rows[0]["key"]}"]')
    first_row.evaluate('node => { window.__incomingProbeRow = node; node.dataset.runtimeProbe = "kept"; }')
    page.locator(f'[data-incoming-conversation="{rows[0]["key"]}"]').click()
    expect(page.locator('#incoming-whatsapp-reader .incoming-whatsapp-reader-header h3')).to_have_text('Person 000')
    # Keyed patch keeps the same row node instead of replacing the list.
    assert page.evaluate("""() => {
        const node = document.querySelector('[data-incoming-conversation="whatsapp:thread-0@s.whatsapp.net"]');
        return Boolean(node && node === window.__incomingProbeRow && node.dataset.incomingRowBound === '1');
    }""")
    second_snapshot = page.evaluate('window.DecisionsRenderMetrics.snapshot()')
    assert second_snapshot['components']['incoming.workspace']['patches'] > first_patches

    show_more.click()
    expect(rows_locator).to_have_count(120)
    expect(page.locator('[data-incoming-show-more="whatsapp"]')).to_have_count(0)


def test_sticky_overview_patches_in_place_and_reports_zero_full_writes(page, fixture_base):
    errors = []
    page.on('pageerror', lambda exc: errors.append(str(exc)))
    _install_api(page, [])
    page.goto(f'{fixture_base}/development/threads/17/')
    expect(page.locator('#thread-sticky-info')).to_be_visible()
    page.wait_for_timeout(500)
    assert errors == []
    snapshot = page.evaluate('window.DecisionsRenderMetrics.snapshot()')
    component = snapshot['components']['sticky-info']
    assert component['renders'] >= 2 and component['patches'] >= 2
    assert component['fullWrites'] == 0
    assert component['inserted'] >= 1
