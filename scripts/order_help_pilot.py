"""Design and replay Order help against an isolated, compiled Merrypak storefront."""
import base64
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from urllib.parse import urlsplit, parse_qs
from playwright.sync_api import sync_playwright, expect
from orders_pilot import OrdersFixture, ORIGIN
from distr.core.planning.order_help import ROUTE, PARENT, STATES

ORDER = dict(reference="ORD-101", payment_status="paid", is_paid=True, created_at="2026-10-09T12:00:00Z")
PATH = ROUTE.replace(':id', ORDER['reference'])
# The editable proposal uses the existing customer shell, before the new route exists.
BODY = {
    "populated": """<dl style="display:flex;flex-wrap:wrap;gap:16px 48px">
    <div><dt>Order reference</dt><dd>ORD-101</dd></div>
    <div><dt>Payment status</dt><dd>Paid</dd></div>
    <div><dt>Placed</dt><dd>09 Oct 2026</dd></div></dl>
    <section><h2>Where can I see my items?</h2><p>Open the order reference in My Orders to view the items and totals.</p></section>
    <section><h2>How do I get a copy?</h2><p>Choose the PDF icon next to your order in My Orders.</p></section>
    <section><h2>What if the PDF does not open?</h2><p>Check your downloads, then try the PDF icon again.</p></section>""",
    "empty": "No order information available.",
    "loading": "Loading order…",
    "failure": 'Could not load this order.<div><button style="min-height:44px;color:#005c91;font-weight:600">Try again</button></div>',
    "missing": "Order unavailable",
}
DESIGN = """html=>{
    const h=document.querySelector('h1');
    h.textContent='Order help';
    const panel=h.parentElement.nextElementSibling;
    panel.outerHTML='<div id="proposal" style="max-width:720px;border:1px solid #ddd;border-radius:4px;font-size:16px;line-height:24px"><div style="padding:16px">'+html+'</div></div><a style="display:inline-flex;align-items:center;min-height:44px;color:#005c91;text-decoration:underline;font-weight:600" href="/shop/orders">Back to orders</a>';
    const style=document.createElement('style');
    style.textContent='#proposal section{border-top:1px solid #ddd;margin-top:16px;padding-top:16px}#proposal dt{font-size:14px;color:#555}#proposal dd,#proposal h2{font-weight:600}#proposal p{margin-top:4px;color:#444}';
    document.head.append(style);
}"""


def view(browser, root, out, state, width, design):
    guest = state == "denied"
    role = "guest" if guest else "customer"
    page = browser.new_page(viewport=dict(width=width,height=844 if width==390 else 836),
                            service_workers='block', timezone_id='Africa/Johannesburg')
    page.clock.set_fixed_time("2026-10-10T12:00:00Z")
    page.set_default_timeout(6000)
    fixture = OrdersFixture(root, SimpleNamespace(path=PARENT if design else PATH, state="populated", role=role))
    fixture.start(page)
    requests, pending = [], []
    def respond(route):
        u = urlsplit(route.request.url)
        if u.netloc == "fixture.invalid" and u.path == "/api/orders-list/" and not design:
            requests.append(parse_qs(u.query))
            if state == "loading":
                pending.append(route)
                return
            if state == "failure":
                return route.fulfill(status=503,json={})
            rows = [ORDER] if state=="populated" else [dict(reference="ORD-101")] if state=="empty" else []
            return route.fulfill(json=dict(count=len(rows),results=rows))
        return fixture.respond(route)
    page.route("**/*", respond)
    page.goto(ORIGIN+(PARENT if design else PATH),wait_until="domcontentloaded")
    if guest:
        page.locator('input[type=password]').first.wait_for()
        assert not requests
    elif design:
        page.get_by_text('ORD-101',exact=True).first.wait_for()
        page.evaluate(DESIGN, BODY[state])
    else:
        page.get_by_text({"populated":"ORD-101","failure":"Try again"}.get(state, BODY[state]),exact=True).first.wait_for()
        assert requests and all(q.get('search')==['ORD-101'] for q in requests)
    page.evaluate("document.fonts.ready")
    page.wait_for_timeout(350)
    assert fixture.role_ok()
    assert urlsplit(page.url).path == ('/login' if guest else PARENT if design else PATH)
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
    png=page.screenshot(path=out/f"{state}-{width}.png", full_page=True, animations="disabled")
    data=page.evaluate(Path(__file__).with_name('orders_layers.js').read_text(),base64.b64encode(png).decode())
    for route in pending:
        route.abort()
    page.close()
    fields={"ORD-101":"reference","Paid":"payment_status","09 Oct 2026":"created_at"}
    for n in data["layers"]:
        text=n.get("characters")
        if text=="Back to orders":
            n["id"]="help-back"
        elif text in fields:
            n["id"]="help-"+fields[text]
            n["binding"]="order.selected."+fields[text]
        elif text=="Order help":
            n["id"]="help-heading"
        elif text and text.startswith('Check your downloads'):
            n["id"]="help-recovery"
    frame=dict(id="help-frame",type="FRAME",name="Order help",x=0,y=0,width=width,
               height=data["height"],children=data["layers"],assets=data["assets"])
    return dict(id=f"help-{state}-{width}",state=state,role=role,viewport=width,
                destination="/login" if guest else ROUTE,frames=[frame])


def capture(root, out, design):
    out.mkdir(parents=True,exist_ok=True,mode=0o700)
    with sync_playwright() as pw:
        browser=pw.chromium.launch()
        try:
            pages=[view(browser,root,out,s,w,design) for s in STATES for w in (1280,390)]
        finally:
            browser.close()
    doc=dict(id="doc-order-help",name="Order help",screen_id="order-help",parent="orders",
             route=ROUTE,renderer="measured-v1",pages=pages,source_file="frontend/src/pages/shop/order_help.jsx")
    (out/"order-help.pen").write_text(json.dumps(dict(format="open-pencil-scene",version="1.0",revision=1,document=doc),indent=2))


if __name__=="__main__":
    mode, root, out = sys.argv[1:]
    assert mode in {"design","built"}
    capture(Path(root),Path(out),mode=="design")
