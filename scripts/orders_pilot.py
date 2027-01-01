"""Capture the compiled Merrypak Orders screen using isolated synthetic responses."""
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
import base64
import json
import sys
from playwright.sync_api import sync_playwright
from inventory_storefront_fixture import Fixture, ORIGIN

ROUTE = '/shop/orders'
STATES = ('populated','empty','loading','failure','denied')


class OrdersFixture(Fixture):
    def respond(self, route):
        url = urlsplit(route.request.url)
        if url.netloc == 'fixture.invalid' and url.path == '/api/orders-list/' and self.signed:
            self.seen.add(url.path)
            if self.job.state == 'loading':
                self.pending = route
                return
            if self.job.state == 'failure':
                return route.fulfill(status=503,json={})
            rows = [] if self.job.state == 'empty' else [
                dict(id=1, reference='ORD-101', created_at='2026-10-09T12:00:00Z',
                     total=120, number_of_items=2, payment_status='paid', is_paid=True)]
            return route.fulfill(json=dict(count=len(rows),results=rows))
        return super().respond(route)


def capture(browser, root, out, state, width):
    role = 'guest' if state == 'denied' else 'customer'
    fixture = OrdersFixture(root, SimpleNamespace(path=ROUTE, state=state, role=role))
    page = browser.new_page(viewport=dict(width=width,height=844 if width==390 else 836),
                            service_workers='block', timezone_id='Africa/Johannesburg')
    # Keep the dynamic footer aligned with the dated synthetic Orders fixture.
    page.clock.set_fixed_time("2026-10-10T12:00:00Z")
    fixture.start(page)
    page.route('**/*',fixture.respond)
    page.goto(ORIGIN+ROUTE, wait_until='domcontentloaded')
    expected = dict(populated='ORD-101',empty='No orders yet',loading='Loading orders',failure='Orders could not be loaded')
    if state=='denied':
        page.locator('input[type=password]').first.wait_for(timeout=8000)
    else:
        page.get_by_text(expected[state]).first.wait_for(timeout=8000)
    page.evaluate('document.fonts.ready')
    page.wait_for_timeout(400)
    assert fixture.role_ok() and urlsplit(page.url).path == ('/login' if state=='denied' else ROUTE)
    stem = out/f'{state}-{width}'
    png = page.screenshot(path=str(stem)+'.png',full_page=True,animations='disabled')
    print(stem,page.url,flush=True)
    data = page.evaluate(Path(__file__).with_name('orders_layers.js').read_text(),base64.b64encode(png).decode())
    if state=='loading':
        fixture.pending.abort()
    placeholder = page.locator('#orders-search').get_attribute('placeholder') if fixture.signed else None
    page.close()
    frame = dict(id='frame-orders',type='FRAME',name='My Orders',x=0,y=0,width=width,
                 height=data['height'],children=data['layers'],assets=data['assets'])
    return dict(id=f'page-orders-{state}-{width}',state=state,role=role,viewport=width,
                input_placeholder=placeholder,
                destination='/login' if state=='denied' else ROUTE,frames=[frame])


if __name__=='__main__':
    with sync_playwright() as pw:
        browser = pw.chromium.launch()
        Path(sys.argv[2]).mkdir(parents=True,exist_ok=True,mode=0o700)
        pages = []
        for state in STATES:
            for width in (1280,390):
                pages.append(capture(browser,Path(sys.argv[1]),Path(sys.argv[2]),state,width))
        browser.close()
        doc = dict(id='doc-orders',name='My Orders',screen_id='orders',route=ROUTE,
                   source_file='frontend/src/pages/shop/orders_list.jsx',pages=pages,
                   viewport=dict(width=1280,height=pages[0]['frames'][0]['height']),renderer='measured-v1')
        (Path(sys.argv[2])/'orders.pen').write_text(json.dumps(dict(format='open-pencil-scene',version='1.0',document=doc)))
