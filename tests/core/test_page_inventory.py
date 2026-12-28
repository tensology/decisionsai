"""Offline project intelligence gates. No customer checkout or database required."""
from copy import deepcopy

from distr.core.planning.project_scan_sitemap import stage_page_inventory
from distr.core.planning.page_inventory import normalize, reconcile


def scan(root, boards=(), observations=()):
    return stage_page_inventory(root, 1, boards, host="shop.test", observations=observations)


def test_guard_and_missing_fixture(tmp_path):
    (tmp_path/"routes.jsx").write_text("""
    // { url: '/removed', view: 'gone' }
    const routes = [{path:'/shop', auth:true, children:[
        {path:'orders/:id', view:'detail', nested:'account'},
        {path:'back', redirect:'/home'}, {path:somePath}
    ]}, {url:'/home', view:'home'}];
    throw new Error("must not execute");
    """)
    boards = [dict(workspace=4, board="x", cards=[
        dict(key="old", route="/removed", lane="public", kind="page"),
        dict(key="orders", route="/shop/orders/:order", lane="public", kind="page")])]
    before = deepcopy(boards)
    a = scan(tmp_path, boards)
    assert a == scan(tmp_path, boards) and boards == before
    rows = {x["route"]: x for x in a["matrix"]}
    assert rows["/shop/orders/:id"]["access"] == "customer"
    assert rows["/shop/orders/:id"]["observations"][0]["nested"] == "account"
    assert rows["/shop/back"]["kind"] == "redirect"
    assert rows["/removed"]["kind"] == "unconfirmed"
    assert a["diff"]["removals"] and len(a["diff"]["reclassifications"]) == 1
    assert any("dynamic route" in x for x in a["discrepancies"])
    assert any("/removed" in x for x in a["discrepancies"])


def test_matching_handlers_only(tmp_path):
    (tmp_path/"urls.py").write_text("""
urlpatterns = [
 path('blog/', views.index), path('blog', views.index),
 path('', views.index), path('', views.other),
 path('api/x', views.index), path('feeds/x.xml', views.index),
 path('admin/', admin.site.urls), path('callback/', views.other)
]
""")
    board = dict(workspace=2, board="a", cards=[
        dict(key=str(i), route=url, kind="page", lane="public")
        for i, url in enumerate(["/", "/", "/blog", "/blog/"])])
    a = scan(tmp_path, [board, dict(board, workspace=5)])
    assert len(a["diff"]["merges"]) == 2 and len(a["diff"]["preserved"]) == 8
    assert len(a["diff"]["conflicts"]) == 1
    assert a["screen_count"] == 3
    assert a["counts"]["api"] == a["counts"]["document"] == a["counts"]["callback"] == 1


def test_template_and_examples(tmp_path):
    (tmp_path/"routes.jsx").write_text("""
    const routes = [{url:'/:slug',view:'cms'}, {url:'/product/:id', view:'product'}];
    """)
    rows = [dict(origin="cms", source="listing", route=x) for x in ["/about", "/terms/"]]
    rows.append(dict(origin="sitemap", source="xml", route="/product/abc"))
    rows.append(dict(origin="home", source="browser", route="/file.pdf"))
    a = scan(tmp_path, observations=rows)
    assert a["counts"]["destination"] == 2 and a["screen_count"] == 2
    assert next(r for r in a["matrix"] if r["owner"] == "product")["examples"] == ["/product/abc"]
    assert len(a["diff"]["additions"]) == 0


def test_scoping_methods_and_state():
    assert normalize("https://EXAMPLE.org/a/?utm_source=a&tab=b") == ("example.org", "/a?tab=b")
    assert "secret" not in normalize("/x?token=secret")[1]
    rows = [dict(route=url, origin="frontend", method=m, source="app.js") for url, m in
            [("/one", "GET"), ("/one", "POST"), ("https://other.test/one", "GET"), ("/one?tab=x","GET")]]
    source = dict(observations=rows, issues=[])
    a = reconcile(1, "first.test", source, [])
    b = reconcile(2, "first.test", source, [])
    assert len({r["id"] for r in a["matrix"] + b["matrix"]}) == 8
    assert a["counts"]["api"] == 1


def test_mounted_and_unmounted(tmp_path):
    (tmp_path/"settings.py").write_text("ROOT_URLCONF='urls'")
    (tmp_path/"urls.py").write_text("urlpatterns=[path('nested/',include('shop.urls'))]")
    for app in ("shop", "old"):
        (tmp_path/app).mkdir()
        (tmp_path/app/"urls.py").write_text("urlpatterns=[path('cart/', views.basket)]")
    (tmp_path/"shop/views.py").write_text("@login_required\ndef basket(r): return render(r, 'cart.html')")
    (tmp_path/"templates").mkdir()
    (tmp_path/"templates/cart.html").write_text('<a href="/checkout">Pay</a>')
    a = scan(tmp_path)
    assert a["screen_count"] == 1
    row = next(r for r in a["matrix"] if r["route"] == "/nested/cart")
    assert row["access"] == "customer" and row["observations"][0]["template"] == "cart.html"
    assert any("unmounted" in x for x in a["discrepancies"])
    assert any(r["route"] == "/checkout" for r in a["matrix"])


def test_ts_and_jsx(tmp_path):
    (tmp_path/"App.tsx").write_text("""
    function page(path:string) {
        if (path === '/tools') return <Tools />;
        switch(path) { case '/a': case '/b': return <About />; }
    }
    const routes = <Route path="/a" element={<ProtectedRoute/>}>
        <Route path="child" element={<Area/>}/>
    </Route>;
    """)
    a = scan(tmp_path)
    rows = {x["route"]:x for x in a["matrix"]}
    assert rows["/a/child"]["access"] == "customer"
    assert rows["/b"]["owner"] == "About" and rows["/tools"]["owner"] == "Tools"


def test_volume_never_creates_cards_or_popup_pages(tmp_path):
    pages = tmp_path / "pages"
    (pages / "shop").mkdir(parents=True)
    (pages / "routes.jsx").write_text("""
    const routes = [
      {url:'/catalogue/:sku',view:'shop_detail'},
      {url:'/basket',view:'shop_basket'},
      {url:'/category/:ids/*',view:'shop_list'},
      {url:'/:slug',view:'core_content'}
    ];
    """)
    (pages / "shop/basket.jsx").write_text("const basket = <ProductModal/>;")
    board = dict(workspace=3, board="shop", cards=[])
    def inventory(n):
        samples = [dict(origin="sitemap", route=f"/{prefix}{i}", source="xml")
                   for i in range(n) for prefix in ("catalogue/", "category/a/", "article-")]
        return scan(tmp_path, [board], samples)
    small, large = inventory(1), inventory(1000)
    assert small["screen_count"] == large["screen_count"] == 4
    assert small["diff"]["additions"] == large["diff"]["additions"]
    assert len(large["diff"]["named_destinations"]) == 1000
    assert next(t["states"] for t in large["templates"] if t["route"] == "/basket") == ["ProductModal"]


def test_product_alias_needs_destination_evidence(tmp_path):
    (tmp_path / "urls.py").write_text("""
urlpatterns = [path('product/<path:sku>', product), path('catalogue/<path:sku>', product)]
""")
    assert scan(tmp_path)["screen_count"] == 2
    observations = [dict(origin="probe", route=f"/{part}/A", status=200, canonical="/catalogue/A",
                         source="public") for part in ("product", "catalogue")]
    confirmed = scan(tmp_path, observations=observations)
    assert confirmed["screen_count"] == 1
    assert len(confirmed["templates"][0]["routes"]) == 2
    observations[0]["status"] = 404
    assert scan(tmp_path, observations=observations)["screen_count"] == 2


def test_redirects_and_wrapped_admin_actions_do_not_count(tmp_path):
    (tmp_path / "urls.py").write_text("""
urlpatterns = [
  path("legacy/", views.OldView.as_view()),
  path("admin/load/", is_staff_logged_in(views.Load.as_view())),
  path("admin/report/", is_staff_logged_in(views.Report.as_view())),
]
""")
    (tmp_path / "views.py").write_text("""
class OldView(RedirectView):
    permanent = True
class Load(APIView):
    def get(self, request):
        return JsonResponse({})
class Report(TemplateView):
    template_name = "report.html"
""")
    a = scan(tmp_path)
    assert a["counts"] == {"redirect": 1, "api": 1, "admin": 1}
    assert a["templates"][0]["access"] == "staff"


def test_static_dashboard_is_one_candidate(tmp_path):
    (tmp_path / "index.html").write_text('<main></main><script src="/live.js"></script>')
    a = scan(tmp_path)
    assert a["screen_count"] == 1
    assert a["templates"][0]["owner"] == "index.html"
    assert any("mount" in item for item in a["discrepancies"])

