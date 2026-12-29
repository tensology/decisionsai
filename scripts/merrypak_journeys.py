"""Merrypak compiled storefront with a disposable, network-isolated API."""
from playwright.sync_api import Error
from distr.core.planning.journeys import Budget, key
from hashlib import sha256
from base64 import urlsafe_b64encode
from types import SimpleNamespace
from urllib.parse import urlsplit

from inventory_storefront_fixture import Fixture, ORIGIN

PRODUCT = dict(sku="AUDIT-BOX", title="Kraft gift box", price=25, images=[],
               quantity_on_hand=20, variants=[], packs=[], sizes=[], colors=[])
ITEM = dict(id=1, sku=PRODUCT["sku"], product_name=PRODUCT["title"],
            quantity=1, qty=1, name=PRODUCT["title"], price=25, unit_price=25, quantity_on_hand=20)


ORDER = dict(billing_address=dict(country="South Africa"), shipping_address={}, created_at="2026-10-09T12:00:00Z", shipping_method="collect", customer_name="Audit Fixture",
             totals=dict(subtotal=25, total=25, shipping=0, tax=3.26), total=25)


class Sandbox(Fixture):
    def __init__(self, root):
        super().__init__(root, SimpleNamespace(path="/", state="empty", role="guest"))
        self.denials = []
        self.requests = []
        self.payment = None
        self.attempts = 0
        self.orders = {"ORD-101": "customer", "ORD-202": "other"}

    def respond(self, route):
        req = route.request
        path = urlsplit(req.url).path
        if not req.url.startswith(ORIGIN+"/api/"):
            return super().respond(route)
        self.requests.append(path)
        if path == "/api/token/" and req.method == "POST":
            self.signed = True
            token = "eyJhbGciOiJub25lIn0."+urlsafe_b64encode(b'{"exp":4102444800}').decode()+".fixture"
            return route.fulfill(json=dict(access=token, refresh=token))
        if path == "/api/basket/add/" and req.method == "POST":
            body = req.post_data_json
            if body.get("sku") != ITEM["sku"] or int(body.get("quantity",0)) != 1:
                return route.fulfill(status=400, json={})
            self.items.append(ITEM.copy())
            return route.fulfill(json=dict(success=True))
        if path == "/api/checkout/" and req.method == "POST" and self.signed:
            if self.payment or self.items != [ITEM] or req.post_data_json.get("payment_method") != "gateway":
                return route.fulfill(status=400, json={})
            self.payment = dict(reference="ORD-303", payment_method="gateway", payment_provider="yoco",
                                payment_status="pending", items=self.items.copy(), **ORDER, is_paid=False)
            self.items.clear()
            return route.fulfill(json=dict(order_reference="ORD-303", payment_provider="yoco"))
        if self.payment and self.signed:
            if path == "/api/checkout/gateway/" and urlsplit(req.url).query == "reference=ORD-303":
                self.attempts += 1
                paid = self.attempts == 2
                self.payment.update(payment_status="paid" if paid else "failed", is_paid=paid)
                state = "success" if paid else "failed"
                return route.fulfill(json=dict(redirect_url=ORIGIN+f"/shop/checkout/gateway/{state}?reference=ORD-303"))
            if path == "/api/checkout/failure/":
                return route.fulfill(json=dict(order=self.payment))
            if path == "/api/orders/ORD-303/":
                return route.fulfill(json=self.payment)
            if path == "/api/gateway/verify-payment/":
                return route.fulfill(json=dict(success=self.payment["is_paid"]))
        if req.method != "GET":
            return route.abort()
        if path == "/api/profile/" and self.signed:
            return route.fulfill(json=dict(first_name="Audit",last_name="Fixture",email="fixture@example.test",
                                           phone="0215312244",customer_type_name="Personal"))
        if path == "/api/returns-list/" and self.signed:
            return route.fulfill(json=dict(count=1,results=[dict(id=1, reference="RET-101",
                order_number="ORD-101",customer_name="Audit Fixture",status="completed",status_display="Completed",created_at="2026-10-09T12:00:00Z")]))
        if path == "/api/root-categories-fast/":
            return route.fulfill(json=[dict(id=5597,title="Packaging",has_children=False)])
        if path.endswith("/products/"):
            return route.fulfill(json=dict(products=[PRODUCT,dict(PRODUCT,sku="ALT",title="Other box")], pagination={"total":2}))
        if path == "/api/products/AUDIT-BOX/":
            return route.fulfill(json=PRODUCT)
        if path.startswith("/api/orders/"):
            ref = path.split("/")[3]
            if not self.signed or self.orders.get(ref) != "customer":
                self.denials.append(ref)
                return route.fulfill(status=403,json=dict(detail="Permission denied"))
            return route.fulfill(json=dict(reference=ref,is_paid=True,payment_status="paid",
                status="delivered",items=[ITEM],**ORDER))
        return super().respond(route)


def start(browser, root):
    context = browser.new_context(service_workers="block", accept_downloads=False)
    sandbox = Sandbox(root)
    context.route("**/*", sandbox.respond)
    context.route_web_socket("**/*", lambda ws: None)
    page = context.new_page()
    context.on("page", lambda popup: popup.close() if popup != page else None)
    page.set_default_timeout(3000)
    sandbox.start(page)
    return page, sandbox
CATEGORY = "/category/5597-packaging"
CHECKOUT = "/shop/checkout"
FAILED = CHECKOUT+"/gateway/failed"
SUCCESS = CHECKOUT+"/gateway/success"
DETAIL = "/shop/orders/ORD-101"


def steps(flow):
    if flow == "purchase":
        yield ("navigation:Categories/button", "Packaging", CATEGORY, "Other box")
        yield ("button", "View Kraft gift box", CATEGORY+"/product/AUDIT-BOX", "Add to Cart")
        yield ("button", "Add to Cart", CATEGORY, "Successfully added to cart")
        yield ("link", "My basket, 1 items", "/shop/basket", "AUDIT-BOX")
        yield ("button", "NEXT", CHECKOUT, "Review checkout requirements")
        yield ("button", "Review checkout requirements", CHECKOUT, "Phone number is required")
        yield ("button", "Close", CHECKOUT, "Review checkout requirements")
        yield ("radio", "Collect from Store", CHECKOUT, "Pickup")
        yield ("radio", "Yoco", CHECKOUT, "You'll be redirected to Yoco")
        yield ("textbox", "Phone Number", CHECKOUT, "Place Order", "0215312244")
        yield ("button", "Place Order", FAILED, "Payment did not process")
        yield ("button", "Retry Payment", SUCCESS, "Payment successful")
    else:
        yield ("textbox", "Email", "/login", "Password", "fixture@example.test")
        yield ("input", "Password", "/login", "Forgot password?", "fixture password")
        yield ("button", "Login", "/", "Search by categories")
        yield ("link", "My profile", "/account/profile", "Personal Information")
        yield ("link", "My Orders", "/shop/orders", "ORD-101")
        yield ("link", "ORD-101", DETAIL, "Payment Received")
        yield ("link", "My Returns", "/shop/returns", "RET-101")
        yield ("open", "/shop/orders/ORD-202", "/shop/orders/ORD-202", "This order is unavailable to your account.")


def template(path):
    if path.startswith(CATEGORY):
        return "/category/:ids/*"
    if path.startswith("/shop/orders/"):
        return "/shop/orders/:id"
    return path


def replay(browser, root, flow, probe=None, images=None):
    page, api = start(browser, root)
    rows = []
    budget = Budget()
    state = "signed in, empty basket" if flow == "purchase" else "guest"
    try:
        if flow == "purchase":
            api.signed = True
            api.start(page)
        page.goto(ORIGIN+("/" if api.signed else "/login"))
        halted = ""
        for spec in steps(flow):
            role, name, expected, landmark, *value = spec
            selector = role+"="+name
            origin = urlsplit(page.url).path.rstrip("/") or "/"
            row = dict(flow=flow, origin=template(origin), action=name, selector=selector,
                       precondition=state, role="customer" if api.signed else "guest",
                       destination=template(expected), control_role=role.split("/")[-1],
                       scope="compiled_fixture", kind="form" if name in {"Login","Place Order"} else "action",
                       result="blocked", viewport="desktop")
            rows.append(row)
            if halted:
                row.update(reason="previous step failed", origin=rows[-2]["destination"])
                continue
            halted = budget.enter((origin, selector))
            if halted:
                row["reason"] = halted
                continue
            try:
                if not page.url.startswith(ORIGIN+"/"):
                    raise ValueError("external")
                if role == "open":
                    page.goto(ORIGIN+name)
                else:
                    scope = page
                    if role.startswith("navigation:"):
                        scope = page.get_by_role("navigation", name="Categories", exact=True)
                    if role == "input":
                        loc = page.locator('input[type=password]')
                        row["selector"] = "input[type=password]"
                    else:
                        loc = scope.get_by_role(row["control_role"], name=name, exact=role!="radio")
                    loc.wait_for(state="visible")
                    if loc.count()!=1:
                        raise ValueError("ambiguous")
                    if role == "radio":
                        row["selector"] = "radio="+loc.aria_snapshot().split('"')[1]
                    if value:
                        loc.fill(value[0])
                    elif role == "radio":
                        loc.check()
                    else:
                        loc.click()
                page.get_by_text(landmark, exact=False).first.wait_for(timeout=6000)
                observed = urlsplit(page.url).path.rstrip("/") or "/"
                if observed != expected or not page.url.startswith(ORIGIN+"/"):
                    raise ValueError("unexpected_redirect")
                if name in {"Add to Cart","NEXT","My basket, 1 items"} and api.items != [ITEM]:
                    raise ValueError("basket mismatch")
                if name == "Review checkout requirements" and (api.payment or not page.get_by_role("dialog").is_visible()):
                    raise ValueError("validation missing")
                if name == "Close":
                    page.get_by_role("dialog").wait_for(state="hidden")
                if name == "Login" and not api.signed:
                    raise ValueError("missing signed-in session")
                if name == "My Returns" and "ORD-101" not in page.locator("body").inner_text():
                    raise ValueError("unrelated return")
                if expected in {FAILED,SUCCESS}:
                    paid = expected == SUCCESS
                    if (api.attempts != 1+int(paid) or api.items or not api.payment or
                            api.payment["items"] != [ITEM] or api.payment["is_paid"] != paid or
                            api.payment["payment_status"] != ("paid" if paid else "failed")):
                        raise ValueError("order mismatch")
                    row.update(order=api.payment.copy(), attempts=api.attempts)
                if role == "open" and ("ORD-202" not in api.denials or "AUDIT-BOX" in page.locator("body").inner_text()):
                    raise ValueError("access boundary failed")
                row.update(result="verified", observed=template(observed), landmark=landmark,
                           basket=[dict(i) for i in api.items], after_role="customer" if api.signed else "guest")
                if images and name in {"View Kraft gift box", "Review checkout requirements", "Place Order",
                                       "Retry Payment", "My Returns", "/shop/orders/ORD-202"}:
                    page.wait_for_timeout(350)
                    frame = page.screenshot(animations="disabled")
                    row["frame"] = sha256(frame).hexdigest()
                    images.mkdir(exist_ok=True)
                    (images/(row["frame"]+".png")).write_bytes(frame)
                if probe:
                    controls = page.evaluate(probe)
                    for control in controls:
                        if control["target"].startswith("/"):
                            control["target"] = template(control["target"].rstrip("/") or "/")
                    row["controls"] = controls
                state = landmark
            except (Error, ValueError) as exc:
                halted = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
                row.update(result="failed", reason=halted, observed=template(urlsplit(page.url).path))
            row["evidence"] = key(row)
        return rows
    finally:
        page.context.close()

