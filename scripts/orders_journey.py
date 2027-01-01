"""Drive the built customer UI. All network requests, including PDF responses, are isolated."""
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit, parse_qs
import sys
from playwright.sync_api import sync_playwright, expect
from orders_pilot import OrdersFixture, ORIGIN, ROUTE


def check(browser,root,width):
    page=browser.new_page(viewport=dict(width=width,height=844),service_workers='block')
    page.set_default_timeout(6000)
    page.set_content('<h1>Order ORD-101</h1>')
    pdf=page.pdf()
    fixture=OrdersFixture(root,SimpleNamespace(path=ROUTE,state='populated',role='customer'))
    fixture.start(page)
    def respond(route):
        u=urlsplit(route.request.url)
        if u.netloc=='fixture.invalid':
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
    page.get_by_role('link',name='ORD-101').click()
    page.wait_for_url('**/shop/orders/ORD-101')
    expect(page.get_by_text('Box',exact=True).first).to_be_visible()
    page.go_back()
    expect(search).to_have_value('101')
    with page.expect_download() as download:
        page.get_by_role('button',name='Download PDF for ORD-101').click()
    assert download.value.suggested_filename=='ORD-101.pdf'
    assert download.value.path().read_bytes()==pdf
    print(width,'search, empty, detail, Back, PDF bytes passed')
    page.close()


if __name__=='__main__':
    with sync_playwright() as pw:
        browser=pw.chromium.launch()
        for width in (1280,390):
            check(browser,Path(sys.argv[1]),width)
        browser.close()
