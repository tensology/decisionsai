"""Disposable network adapter for Merrypak's compiled UI and Django template.
Fixtures mirror frontend/tests/order-history.spec.js and checkout-requirements.spec.js.
No requests are forwarded. No credentials or customer database are read.
"""
from pathlib import Path
import subprocess
from urllib.parse import urlsplit, unquote

ORIGIN = "https://fixture.invalid"


class Fixture:
    def __init__(self, root, job):
        self.root = root
        self.job = job
        self.seen = set()
        self.signed = job.role == "customer" and job.state != "expired"
        self.items = []
        if job.state.endswith("filled"):
            self.items = [dict(id=1, sku="AUDIT-BOX", product_name="Kraft box", quantity=1,
                               unit_price=30, quantity_on_hand=10)]
        self.staff = job.path.startswith("/admin/")
        if self.staff:
            self.html = subprocess.check_output([
                Path.home()/".virtualenvs/merrypak/bin/python",
                Path(__file__).with_name("inventory_staff_fixture.py"),
                root/"backend/webapp", job.role], timeout=15)
            self.denied = self.html.strip()==b"denied"

    def start(self, page):
        page.add_init_script("""
        if (location.origin === 'https://fixture.invalid') {
          localStorage.setItem('merrypak_eula_accepted','true');
          localStorage.setItem('merrypak_eula_version','2026-08-26');
          localStorage.setItem('merrypak_cookie_preferences',JSON.stringify({version:1,necessary:true,analytics:false}));
        }""")
        if self.job.state=="expired":
            page.add_init_script("""
            if (location.origin === 'https://fixture.invalid') {
              const claims = btoa(JSON.stringify({exp:1}));
              localStorage.setItem('access','eyJhbGciOiJub25lIn0.'+claims+'.fixture');
            }""")
        if self.signed and not self.staff:
            page.add_init_script("""
            if (location.origin === 'https://fixture.invalid') {
              const claims = btoa(JSON.stringify({exp:Math.floor(Date.now()/1000)+3600}));
              localStorage.setItem('access','eyJhbGciOiJub25lIn0.'+claims+'.fixture');
            }""")

    def role_ok(self):
        if self.staff:
            return self.denied == (self.job.role != "staff")
        if self.signed:
            return "/api/profile/" in self.seen and (self.job.path != "/shop/orders" or "/api/orders-list/" in self.seen)
        return self.job.role == "guest"

    def respond(self, route):
        req = route.request
        url = urlsplit(req.url)
        if url.netloc!="fixture.invalid" or url.scheme!="https":
            return route.abort()
        path = unquote(url.path)
        self.seen.add(path)
        if self.staff and path == "/admin/commands/catalogue/preflight/":
            return route.fulfill(json=dict(success=True, files=[], has_errors=False, has_warnings=False))
        if req.method not in ("GET","HEAD","OPTIONS"):
            return route.abort()
        if self.staff and path == "/admin/commands/api/active-task/":
            return route.fulfill(json={"active":False})
        if self.staff:
            if path == self.job.path:
                if self.denied:
                    return route.fulfill(status=403,content_type="text/html",body="<h1>Permission denied</h1>")
                return route.fulfill(content_type="text/html; charset=utf-8", body=self.html)
            if not path.startswith("/static/"):
                return route.abort()
            root = self.root/"backend/webapp/static"
            path = path[7:]
        else:
            root = self.root/"frontend/dist"
            if req.resource_type=="document":
                path = "/index.html"
            elif path.startswith("/api/"):
                orders = [] if self.job.state=="orders-empty" else [dict(id=1,reference="ORD-101",total=120)]
                data = {
                    "/api/products/AUDIT-BOX/":dict(sku="AUDIT-BOX",title="Kraft gift box",price=25,
                          description="A kraft gift box with a clear lid.",images=[],packs=[],sizes=[],colors=[],variants=[]),
                    "/api/session/":dict(session_id="fixture",shop_data={},authenticated=self.signed),
                    "/api/profile/":dict(email="fixture@example.test", customer_type_name="Personal"),
                    "/api/orders-list/":dict(count=len(orders),results=orders),
                    "/api/basket/":dict(items=self.items),"/api/delivery-addresses/":[],
                }.get(path,[])
                if path.startswith("/api/basket/count/"):
                    data = dict(count=len(self.items))
                return route.fulfill(json=data)
        file = (root/path.lstrip("/")).resolve()
        if file.is_relative_to(root.resolve()) and file.is_file():
            return route.fulfill(path=file)
        return route.fulfill(status=404)

