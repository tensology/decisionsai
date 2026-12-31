"""Offline Phase 5 browser audit. All requests are locally fulfilled, no user tabs or server."""
import json
import os
import sys
from pathlib import Path
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from distr.core.planning.sitemap_overview import ROOT as BASE, overview, evidence_image, read

FILES = ROOT / "distr/gui/web/static/development/planning"
SUPPORT = ROOT / "tests/ui/support"
OUT = BASE / "sitemap-phase5"


def run(browser, pid, width, height):
    data = overview(pid)
    inv = read(BASE / f"page-inventory-phase1/project-{pid}.json")
    cat = read(BASE / f"page-states-phase2/final/{pid}/catalogue.json")
    assert len(data["pages"]) == len(inv.get("templates", [])) == len({p["id"] for p in data["pages"]})
    assert sum(len(p["variants"]) for p in data["pages"]) == len(cat["results"]) + (2 if pid == 2 else 0)
    assert len(data["unresolved"]) == len(inv.get("unresolved", []))
    assert sum(len(p["aliases"]) for p in data["pages"]) + sum(
        len(data[k]) for k in ["technical","legacy","transitions"]) == len(inv.get("matrix", []))
    log = dict(project=pid,width=width,views={},keys=[],requests=[],errors=[])
    out = OUT / str(pid)
    out.mkdir(parents=True, exist_ok=True)
    page = browser.new_page(viewport=dict(width=width,height=height))
    page.set_default_timeout(4000)
    page.on("pageerror", lambda e: (print(e.stack), log["errors"].append(str(e))))

    def serve(route):
        req = route.request
        path = req.url.split('?')[0].split('/')[-1]
        log["requests"].append([req.method,path])
        if req.method != 'GET' or not req.url.startswith("https://local.test/"):
            log["errors"].append(req.url)
            return route.abort()
        if path in ("sitemap-overview.js","sitemap-tree-layout.js","sitemap-overview.css"):
            return route.fulfill(content_type="text/css" if path.endswith(".css") else "text/javascript",
                                 body=((SUPPORT if path == "sitemap-overview.js" else FILES)/path).read_text())
        if path.endswith(".png"):
            return route.fulfill(content_type="image/png",body=evidence_image(pid,path[:-4]))
        if path:
            log["errors"].append(path)
            return route.abort()
        return route.fulfill(content_type="text/html",body='<style>body{margin:0}main{height:100vh}</style>'
            '<link rel="stylesheet" href="sitemap-overview.css"><main class="plan-preview"></main>')

    page.route("**/*", serve)
    page.goto("https://local.test/")

    def mount(model):
        page.evaluate("""async data=>{
          const {mountOverview}=await import('./sitemap-overview.js');
          window.state={};window.canvas=false;
          mountOverview(document.querySelector('main'),data,state,k=>'/'+k+'.png',()=>window.canvas=true)
        }""",model)

    def snap(name):
        page.evaluate("()=>Promise.all([...document.images].map(i=>i.decode()))")
        stats = page.evaluate("""()=>{
            const root=document.querySelector('.site-overview');
            const buttons=[...root.querySelectorAll('button,input,select')].filter(b=>b.offsetWidth);
            const rects=buttons.map(b=>{const r=b.getBoundingClientRect();r.pane=!!b.closest('.sm-scroll');return r}).sort((a,b)=>a.top-b.top);
            const overlap=rects.some((a,i)=>{
                for(let j=i+1;j<rects.length&&rects[j].top<a.bottom-0.5;j++)
                    if(rects[j].pane===a.pane&&rects[j].left<a.right-0.5&&rects[j].right>a.left+0.5)return true;
                return false;
            });
            return {overflow:Math.max(document.documentElement.scrollWidth-innerWidth,
              ...[...root.querySelectorAll('.sm-scroll,button')].map(e=>e.scrollWidth-e.clientWidth)),
              minFont:Math.min(...buttons.map(b=>parseFloat(getComputedStyle(b).fontSize))),
              overlap, rows:buttons.length};
        }""")
        log["views"][name] = stats
        page.screenshot(path=str(out/f"{width}-{name}.png"))
        assert stats["overflow"] <= 1 and stats["minFont"] >= 12 and not stats["overlap"], (pid,width,name,stats)

    def key(k):
        return page.locator('[data-key="'+k+'"]')

    def enter(k):
        key(k).press("Enter")
        log["keys"].append(k)

    def back():
        page.keyboard.press("Escape")
        log["keys"].append("Escape")

    mount(data)
    snap("overview")
    if pid == 2:
        assert page.locator('.sm-grid button').count() == 7
        assert page.locator('.sm-grid button').evaluate_all('els=>els.every(e=>e.getBoundingClientRect().bottom<=innerHeight)')
        for branch,route in (("Customer account","/shop/orders"),("Shopping","/shop/checkout")):
            uid = "page:"+next(r["id"] for r in data["pages"] if r["route"] == route)
            enter("group:"+branch)
            snap(branch.split()[0])
            enter(uid)
            snap(route.split("/")[-1])
            assert page.locator("h2").inner_text().lower() == route.split("/")[-1]
            if branch == "Customer account":
                page.locator('[data-field="state"]').select_option('orders-empty')
                snap("empty")
                enter("compare")
                snap("compare")
                if width==390:
                    for i in (0,1):
                        page.locator("figure").nth(i).evaluate("e=>e.scrollIntoView({block:'start'})")
                        snap("media"+str(i))
                back()
                assert key("compare").evaluate("e=>document.activeElement===e")
                assert page.locator('[data-field="state"]').input_value()=="orders-empty"
                page.locator('[data-field="role"]').select_option('guest')
                snap("redirect")
            back()
            assert key(uid).evaluate("e=>document.activeElement===e")
            back()
        page.locator("input").fill("/about-us")
        assert page.locator('[data-key^="page:"]').count()==1
        snap("alias")
        page.keyboard.press("Enter")
        assert page.locator("h2").count() and page.locator("h2").inner_text()=="Content page",page.evaluate("state")
        back()
        enter("review")
        snap("review")
    for name in ("Journeys","Engineering"):
        enter("view:"+name)
        snap(name)
    enter("canvas")
    assert page.evaluate("window.canvas")
    if pid==2:
        for size in (59,500):
            model = dict(data)
            if size==500:
                model["pages"]=[dict(data["pages"][0],id=str(n),route="/test/page-"+str(n),aliases=[]) for n in range(500)]
            mount(model)
            log[str(size)] = page.evaluate("""async query=>{
                const input=document.querySelector('input');
                const t=performance.now();
                input.value=query;input.dispatchEvent(new Event('input',{bubbles:true}));
                const panel=document.querySelector('.sm-scroll');
                const results=panel.querySelectorAll('[data-key^="page:"]').length;
                panel.getBoundingClientRect();const end=performance.now();
                panel.scrollTop=panel.scrollHeight;
                await new Promise(r=>requestAnimationFrame(()=>requestAnimationFrame(r)));
                return {searchMs:end-t,scrollMs:performance.now()-end,results};
            }""","/" if size==59 else "/test/")
            assert log[str(size)]["results"]==size
            snap("search"+str(size))
    assert not log["errors"], log["errors"]
    page.close()
    (out/f"{width}.json").write_text(json.dumps(log,indent=2))
    print(pid,width,len(data["pages"]),len(data["technical"]),log.get("500"),flush=True)


if __name__ == "__main__":
    os.umask(0o077)
    projects = [int(n) for n in sys.argv[1:]] or [2]
    with sync_playwright() as pw:
        browser=pw.chromium.launch()
        try:
            for project in projects:
                for viewport in [(1440,900),(390,844)]:
                    run(browser,project,*viewport)
        finally:
            browser.close()
