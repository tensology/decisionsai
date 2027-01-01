"""Drive the built customer UI. All network requests, including PDF responses, are isolated."""
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit, parse_qs
import sys
from playwright.sync_api import sync_playwright, expect
from orders_pilot import OrdersFixture, ORIGIN, ROUTE


def check(browser,root,width,evidence=None):
    page=browser.new_page(viewport=dict(width=width,height=844),service_workers='block')
    page.set_default_timeout(6000)
    page.set_content('<h1>Order ORD-101</h1>')
    pdf=page.pdf()
    fixture=OrdersFixture(root,SimpleNamespace(path=ROUTE,state='populated',role='customer'))
    fixture.start(page)
    mode = 'list'
    calls = []
    def respond(route):
        u=urlsplit(route.request.url)
        if u.netloc=='fixture.invalid':
            if mode != 'list' and u.path.startswith('/api/orders'):
                query = parse_qs(u.query)
                calls.append((u.path,route.request.method,query.get('search')))
                if mode=='retry':
                    return route.fulfill(status=503,json={})
                if mode=='forbidden':
                    return route.fulfill(status=403,json={})
                if mode=='partial' or query.get('page') == ['0']:
                    rows=[dict(reference='ORD-101'+str(i),payment_status='paid') for i in range(10)]
                    return route.fulfill(json=dict(count=10 if mode=='partial' else 11,results=rows))
                return route.fulfill(json=dict(count=11,results=[dict(reference='ORD-101',payment_status='paid',
                    created_at='2026-10-09T12:00:00Z',billing_address='PRIVATE FIXTURE')]))
            if u.path=='/api/orders/ORD-101/pdf/':
                return route.fulfill(content_type='application/pdf',body=pdf)
            if u.path=='/api/orders/ORD-101/':
                return route.fulfill(json=dict(reference='ORD-101',is_paid=True,payment_method='gateway',
                    payment_status='paid',total=120,shipping_method='collect',items=[dict(id=1,sku='BOX',name='Box',price=60,qty=2)]))
            if u.path=='/api/orders-list/' and parse_qs(u.query).get('search')==['unmatched']:
                return route.fulfill(json=dict(count=0,results=[]))
        return fixture.respond(route)
    page.route('**/*',respond)
    page.goto(ORIGIN+ROUTE)
    search=page.get_by_role('searchbox',name='Search orders')
    expect(search).to_have_attribute('placeholder','Search by order # or reference')
    expect(page.get_by_placeholder('Search products' if width==390 else 'Search for Products',exact=True)).to_be_visible()
    search.fill('unmatched')
    expect(page.get_by_text('No matching orders')).to_be_visible()
    search.fill('101')
    page.get_by_role('link',name='ORD-101',exact=True).click()
    page.wait_for_url('**/shop/orders/ORD-101')
    expect(page.get_by_text('Box',exact=True).first).to_be_visible()
    page.go_back()
    expect(search).to_have_value('101')
    with page.expect_download() as download:
        page.get_by_role('button',name='Download PDF for ORD-101').click()
    assert download.value.suggested_filename=='ORD-101.pdf'
    assert download.value.path().read_bytes()==pdf
    print(width,'search, empty, detail, Back, PDF bytes passed')
    if evidence:
        evidence.mkdir(exist_ok=True,parents=True)
        link=page.get_by_role('link', name='Order help for ORD-101')
        expect(link).to_have_attribute('href','/shop/orders/ORD-101/help')
        page.screenshot(path=evidence/f'orders-{width}.png')
        mode='retry'
        link.click()
        retry=page.get_by_role('button',name='Try again')
        expect(retry).to_be_visible()
        mode='help'
        retry.click()
        expect(page.get_by_text('ORD-101',exact=True)).to_be_visible()
        expect(page.get_by_text('PRIVATE FIXTURE')).to_have_count(0)
        expect(page.get_by_text('Where can I see my items?')).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        back=page.get_by_role('link',name='Back to orders',exact=True)
        expect(back).to_have_attribute('href',ROUTE)
        # Exercise the check against a deliberately broken control, then restore it.
        back.evaluate("e=>e.removeAttribute('href')")
        assert page.get_by_role('link',name='Back to orders',exact=True).count()==0
        page.get_by_text('Back to orders',exact=True).evaluate("(e,href)=>e.setAttribute('href',href)",ROUTE)
        mode='list'
        back.click()
        expect(search).to_have_value('101')
        expect(link).to_be_visible()
        for mode in ('partial','forbidden'):
            page.goto(ORIGIN+ROUTE+'/ORD-101/help')
            expect(page.get_by_text('Order unavailable',exact=True)).to_be_visible()
            assert 'ORD-101' not in page.locator('body').inner_text()
        assert calls and all(c==('/api/orders-list/','GET',['ORD-101']) for c in calls),calls
        print(width,'help, retry, exact paginated match, return, partial match, 403 and broken link check passed')
    page.close()


if __name__=='__main__':
    with sync_playwright() as pw:
        browser=pw.chromium.launch()
        for width in (1280,390):
            check(browser,Path(sys.argv[1]),width,Path(sys.argv[2]) if len(sys.argv)>2 else None)
        browser.close()
