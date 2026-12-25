"""Incoming WhatsApp deep links, bottom anchoring, and draft visibility."""
import re
import socket
import threading
import time
from pathlib import Path
from urllib.parse import quote

import pytest
from playwright.sync_api import expect

from tests.ui.test_development_harness_playwright import _install_api

pytestmark = pytest.mark.e2e_playwright
SHOTS = Path('/tmp/decisions-incoming-whatsapp-drafts')
@pytest.fixture
def fixture_base():
    """Isolated page fixture with the template globals used by base.html."""
    import uvicorn
    from fastapi import FastAPI, Request
    from fastapi.responses import HTMLResponse
    from fastapi.staticfiles import StaticFiles
    from fastapi.templating import Jinja2Templates

    web = Path(__file__).resolve().parents[2] / 'distr' / 'gui' / 'web'
    templates = Jinja2Templates(directory=str(web / 'templates'))
    templates.env.globals['static_v'] = lambda _path: 'test'
    app = FastAPI()
    app.mount('/static', StaticFiles(directory=str(web / 'static')), name='static')
    app.mount('/assets', StaticFiles(directory=str(web.parents[2] / 'assets')), name='assets')

    @app.get('/development/{path:path}', response_class=HTMLResponse)
    async def page(request: Request, path: str):
        from distr.core.workflow.development_control import DEVELOPMENT_TIMER_MENU
        return templates.TemplateResponse(request, 'workflows/studio.html', {
            'base_path': '/development', 'internal_api_token': '', 'app_version': 'test',
            'chat_js_mtime': '0', 'development_timer_menu': DEVELOPMENT_TIMER_MENU})

    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        listener.listen()
        url = f'http://127.0.0.1:{listener.getsockname()[1]}'
        server = uvicorn.Server(uvicorn.Config(app, log_level='warning'))
        thread = threading.Thread(target=server.run, kwargs={'sockets': [listener]}, daemon=True)
        thread.start()
        try:
            for _ in range(100):
                if server.started:
                    break
                time.sleep(0.05)
            else:
                pytest.fail('Isolated Incoming fixture did not become ready')
            yield url
        finally:
            server.should_exit = True
            thread.join(timeout=5)


JULIE = '53567016697932@lid'
JULIE_KEY = f'whatsapp:{JULIE}'


def _message(n, text, thread=JULIE, label='Julie Tobiansky', **extra):
    return {'key': f'whatsapp:{thread}:{n}', 'database_id': n, 'source': 'whatsapp',
            'source_thread_id': thread, 'source_message_id': f'message-{n}',
            'conversation_label': label, 'chat_type': 'private',
            'sender': label, 'text': text, 'from_me': False,
            'created_at': f'2026-12-24T09:{n // 60:02d}:{n % 60:02d}Z', **extra}


def _open(page, fixture_base, *, url_suffix=''):
    _install_api(page, [])
    rows = [_message(n, f'Message number {n}') for n in range(1, 31)]
    rows.append(_message(31, 'Last message from Julie', thread='other@s.whatsapp.net', label='Other person'))
    page.route('**/api/workflows/studio/incoming?*', lambda route: route.fulfill(json={
        'items': rows, 'links': [], 'channels': {},
    }))
    page.route('**/api/workflows/studio/incoming/proposals?*', lambda route: route.fulfill(json={'proposals': []}))
    page.route('**/api/workflows/studio/incoming/whatsapp/history?*', lambda route: route.fulfill(json={
        'items': [], 'has_older': False,
    }))
    page.route('**/api/workflows/studio/incoming/source-replies?*', lambda route: route.fulfill(json={
        'drafts': [{
            'id': 'draft-julie', 'chat_id': 5971, 'response_id': 5972,
            'source_key': JULIE_KEY, 'status': 'draft',
            'text': 'Hi Julie,\n\nThe catalogue cleanup is complete and live.',
            'target': {'channel': 'whatsapp', 'jid': JULIE, 'label': 'Julie Tobiansky'},
            'created_at': '2026-12-24T10:00:00', 'modified_at': '2026-12-24T10:00:00',
        }],
    }))
    page.goto(f'{fixture_base}/development/incoming/{url_suffix}')
    return page.locator('#incoming-whatsapp-reader')


@pytest.mark.parametrize('width', [390, 1280])
def test_deep_link_keeps_conversation_scrolls_to_latest_and_shows_draft(page, fixture_base, width):
    page.set_viewport_size({'width': width, 'height': 900})
    reader = _open(page, fixture_base, url_suffix=f'?folder=whatsapp&conversation={quote(JULIE_KEY, safe="")}')
    expect(page.locator('#incoming-panel-whatsapp')).to_be_visible()
    expect(page.locator(f'[data-incoming-conversation="{JULIE_KEY}"]')).to_have_class(re.compile(r'\bselected\b'))
    expect(reader.locator('.incoming-whatsapp-reader-header h3')).to_have_text('Julie Tobiansky')
    expect(reader.locator('[data-incoming-source-draft] textarea')).to_have_value(
        'Hi Julie,\n\nThe catalogue cleanup is complete and live.'
    )
    expect(page).to_have_url(f'{fixture_base}/development/incoming/?folder=whatsapp&conversation={quote(JULIE_KEY, safe="")}')
    page.wait_for_function("""() => {
        const messages = document.querySelector('#incoming-whatsapp-reader .incoming-whatsapp-messages');
        return messages && messages.scrollHeight > messages.clientHeight
            && messages.scrollHeight - messages.scrollTop - messages.clientHeight <= 30;
    }""")
    SHOTS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SHOTS / f'deep-link-{width}.png'), animations='disabled')

    # Reload keeps the same conversation and draft, still anchored at the latest message.
    page.reload()
    expect(reader.locator('.incoming-whatsapp-reader-header h3')).to_have_text('Julie Tobiansky')
    expect(reader.locator('[data-incoming-source-draft]')).to_be_visible()
    expect(page).to_have_url(f'{fixture_base}/development/incoming/?folder=whatsapp&conversation={quote(JULIE_KEY, safe="")}')


def test_clicking_conversation_updates_url_and_reload_relocks(page, fixture_base):
    page.set_viewport_size({'width': 1280, 'height': 900})
    reader = _open(page, fixture_base)
    page.locator('#incoming-folder-whatsapp').click()
    expect(page).to_have_url(f'{fixture_base}/development/incoming/?folder=whatsapp&conversation={quote(JULIE_KEY, safe="")}')
    page.locator(f'[data-incoming-conversation="{JULIE_KEY}"]').click()
    expect(page).to_have_url(f'{fixture_base}/development/incoming/?folder=whatsapp&conversation={quote(JULIE_KEY, safe="")}')
    expect(reader.locator('.incoming-whatsapp-reader-header h3')).to_have_text('Julie Tobiansky')
    expect(reader.locator('[data-incoming-source-draft]')).to_be_visible()
    page.reload()
    expect(reader.locator('.incoming-whatsapp-reader-header h3')).to_have_text('Julie Tobiansky')
    expect(reader.locator('[data-incoming-source-draft]')).to_be_visible()
