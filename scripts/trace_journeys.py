"""Read-only collection and offline compilation of staged journey revisions."""
import argparse
from collections import Counter
import json
import os
import sqlite3
from pathlib import Path

from capture_states import ROOT, PUBLIC, ORIGIN, Fixture, Job, specifications, save, sync_playwright
from distr.core.planning.state_capture import capture
from distr.core.planning.journeys import compile_graph, key, project_edges
from distr.core.planning.state_audit import audit

BASE = Path.home()/".decisions/evidence"
OUT = BASE/"journeys-phase3"
CONTROLS = r"""() => {
 const list = [...document.querySelectorAll('a[href],button,input:not([type=hidden]),select,textarea,summary,[role=tab],[role=button],[role=link],[role=menuitem]')]
 const clean = s => (s || '').replace(/\s+/g,' ').trim().slice(0,90)
 const rows = list.filter(e=>e.checkVisibility({visibilityProperty:true,opacityProperty:true}) &&
   e.getClientRects().length && !e.closest('[inert],[aria-hidden=true]')).map(e=>{
   const name = clean(e.getAttribute('aria-labelledby')?.split(/\s+/).map(id=>document.getElementById(id)?.innerText).join(' ') ||
     e.getAttribute('aria-label') || e.labels?.[0]?.innerText || e.innerText || e.querySelector('img')?.alt ||
     e.title || e.placeholder || (e.type==='submit' && e.value))
   const role = e.getAttribute('role') || ({A:'link',BUTTON:'button',SUMMARY:'button',SELECT:'combobox'}[e.tagName]) ||
     (['submit','button','reset'].includes(e.type)?'button': ['radio','checkbox'].includes(e.type)?e.type:'textbox')
   const url = e.href ? new URL(e.href,location.href) : null
   const target = !url ? '' : url.origin!==location.origin || !/^https?:$/.test(url.protocol)?'external':
     url.search ? 'parameterized' : url.pathname
   const kind = e.type==='submit' && e.form ? 'form' : e.closest('nav,header,footer,[role=navigation]')?'menu':'action'
   return {name,role,target,kind,disabled:e.matches(':disabled,[aria-disabled=true]')}
 })
 for(const x of rows){
   x.ambiguous = !x.name || rows.filter(y=>y.name===x.name && y.role===x.role).length!==1
   if(/@|\d{5,}|[a-zA-Z0-9_-]{32}/.test(x.name)){x.name='[redacted]';x.ambiguous=true}
 }
 return rows
}"""


def inputs(pid):
    inv = json.loads((BASE/f"page-inventory-phase1/project-{pid}.json").read_text())
    cat = json.loads((BASE/f"page-states-phase2/final/{pid}/catalogue.json").read_text())
    if pid != inv["project"] or pid != cat["project"] or cat["inventory"] != inv["dry_runs"][0]:
        raise ValueError("inventory mismatch")
    return inv, cat


def collect(browser, pid, root):
    inv, cat = inputs(pid)
    origin = "https://"+PUBLIC[pid] if pid in PUBLIC else ""
    if pid == 10:
        origin = "https://spoortrack.com"
    approved = []
    for page in inv.get("templates", []):
        for spec in specifications(pid, page, origin):
            spec.setdefault("final", spec["path"])
            for size in ("desktop", "phone"):
                approved.append(Job(page["id"], ORIGIN if "fixture" in spec else origin, viewport=size, **spec))
    allowed = {p["route"] for p in inv.get("templates", [])}
    rows = []
    for r in cat["results"]:
        if r["status"] != "verified":
            continue
        j = Job(**r["job"])
        if j not in approved:
            raise ValueError(j)
        f = Fixture(root, j) if j.origin == ORIGIN else None
        result = capture(browser, j, None, {origin, ORIGIN}, f, observe=lambda p:p.evaluate(CONTROLS))
        for c in result.get("controls", []):
            if c["target"].startswith("/"):
                c["target"] = c["target"].rstrip("/") or "/"
            if c["target"] not in allowed | {"", "external", "parameterized"}:
                c["target"] = "unmapped"
        rows.append(dict(job=r["job"], evidence=r["viewport"], status=result["status"],
                         controls=result.get("controls", [])))
    folder = OUT/str(pid)
    folder.mkdir(parents=True, exist_ok=True)
    save(folder/"controls.json", rows)
    (folder/"links.json").unlink(missing_ok=True)
    print(pid, len(rows), sum(len(x["controls"]) for x in rows), flush=True)


def load(path, default=None):
    return json.loads(path.read_text()) if path.exists() else default


def public_links(browser, pid):
    """One ordinary same-origin anchor per approved destination and viewport, in a fresh guest context."""
    from distr.core.planning.state_capture import PROBE, path_of
    from distr.core.planning.journeys import stop_reason
    inv, cat = inputs(pid)
    folder = OUT/str(pid)
    host = "https://"+PUBLIC.get(pid, "")
    if pid == 10:
        host = "https://spoortrack.com"
    approved = set()
    for page in inv.get("templates", []):
        for spec in specifications(pid, page, host if pid in PUBLIC else ""):
            if "fixture" not in spec and spec.get("consent") != "overlay":
                spec.setdefault("final", spec["path"])
                for size in ("desktop", "phone"):
                    approved.add(Job(page["id"], host, viewport=size, **spec))
    seen = {Job(**r["job"]) for r in cat["results"] if r["status"] == "verified"}
    sources = [(Job(**r["job"]),r) for r in load(folder/"controls.json")
               if r["status"] == "verified" and Job(**r["job"]) in approved & seen]
    targets = {(j.path,j.viewport):j for j, _ in sources}
    done, rows = set(), []
    for j, source in sorted(sources, key=lambda p:(p[0].path not in {"/","/login"},p[0].viewport)):
        for c in source["controls"]:
            target = targets.get((c["target"], j.viewport))
            if (not target or (target.path, j.viewport) in done or target.path == j.path or c["role"] != "link"
                    or stop_reason(c) != "not_approved"):
                continue
            done.add((target.path, j.viewport))
            row = dict(flow="public", origin=j.path, destination=target.path, role="guest",
                       after_role="guest", precondition=j.state, action=c["name"], kind=c["kind"],
                       selector="link="+c["name"], control_role="link", viewport=j.viewport,
                       scope="public", result="failed", source=source["evidence"])

            def follow(page):
                link = page.get_by_role("link", name=c["name"], exact=True)
                if link.count()!=1 or not link.evaluate("""(a, url) => a.tagName==='A' &&
                    !a.hasAttribute('download') && !a.hasAttribute('onclick') &&
                    (!a.target || a.target==='_self') && (a.href===url || a.href===url+'/')""", host+target.path):
                    return "changed_or_ambiguous"
                link.scroll_into_view_if_needed(timeout=3500)
                covered = link.evaluate("""a => {
                    const r = a.getBoundingClientRect()
                    return !a.contains(document.elementFromPoint(r.left+r.width/2,r.top+r.height/2))
                }""")
                if covered:
                    row["input"] = "keyboard"
                    row["pointer_obstructed"] = True
                    link.press("Enter", timeout=3500)
                else:
                    row["input"] = "pointer"
                    link.click(timeout=8000)
                page.wait_for_url(lambda url: url in {host+target.path, host+target.path+"/"}, timeout=10000, wait_until="domcontentloaded")
                for _ in range(10):
                    page.wait_for_timeout(400)
                    state = page.evaluate(PROBE, dict(landmark=target.landmark, control=target.control))
                    if page.url not in {host+target.path, host+target.path+"/"}:
                        return "unexpected_redirect"
                    if (state["matched"] and state["control"] and not any(state[k] for k in
                            ("error","shell","overlay","broken","pending")) and state["login"] == (target.path=="/login")):
                        row.update(observed=path_of(page.url), landmark=target.landmark, result="verified")
                        return "verified"
                return "destination_not_ready"

            result = capture(browser, j, None, {host}, observe=follow, follow=target)
            if row["result"] != "verified":
                row["reason"] = result.get("controls",result["status"])
            row["evidence"] = key(row)
            rows.append(row)
    if rows:
        save(folder/("links-"+key(rows)+".json"), rows)
    save(folder/"links.json", rows)
    print(pid, len(rows), sum(r["result"]=="verified" for r in rows), flush=True)


def operate(folder, pid, mode, edge=None):
    history = load(folder/"history.json", [])
    current = load(folder/(history[-1]+".json")) if history else None
    if mode == "build":
        inv, cat = inputs(pid)
        audit(BASE/f"page-states-phase2/final/{pid}", inv)
        controls = load(folder/"controls.json", [])
        fixture = load(folder/"traces.json", [])
        traces = fixture + load(folder/"links.json", [])
        if any(t["result"] == "verified" and t.get("evidence") != key({k:v for k,v in t.items() if k!="evidence"})
               for t in traces):
            raise ValueError("trace integrity mismatch")
        if len(controls) != cat["counts"].get("verified", 0) or (pid == 2 and not fixture):
            raise ValueError("collect or replay first")
        graph = compile_graph(inv, cat, controls, traces, current)
        revision = graph["revision"]
        save(folder/(revision+".json"), graph)
        if not history or history[-1] != revision:
            history.append(revision)
        save(folder/"history.json", history)
        print(pid, revision, len(graph["matrix"]), len(graph["unverified"]), flush=True)
    elif mode == "rollback":
        if len(history) < 2:
            raise ValueError("no previous revision")
        save(folder/"history.json", history[:-1])
    elif mode in ("confirmed", "unresolved"):
        if not current or edge not in {r["id"] for r in current["matrix"]}:
            raise ValueError("unknown relationship")
        path = folder/"reviews.json"
        save(path, {**load(path, {}), edge: mode})
    elif mode == "review":
        if not current:
            raise ValueError("build first")
        reviews = load(folder/"reviews.json", {})
        print(json.dumps(dict(graph=current, reviews=reviews, edges=list(project_edges(current, reviews)))))


def verify_merrypak(folder, graph):
    from hashlib import sha256
    matrix = graph["matrix"]
    replayed = [r for r in matrix if r.get("scope") == "compiled_fixture"]
    assert len(replayed) == 20
    for row in replayed:
        assert all(row[k] for k in ("origin","action","precondition","destination","selector","evidence"))
        assert row["result"] == "verified" and row["observed"] == row["destination"]
        if row.get("frame"):
            assert sha256((folder/"images"/(row["frame"]+".png")).read_bytes()).hexdigest() == row["frame"]
    steps = {r["action"]:r for r in replayed}
    assert steps["View Kraft gift box"]["destination"] == steps["Packaging"]["destination"]
    assert "required" in steps["Review checkout requirements"]["landmark"]
    basket = steps["NEXT"]["basket"]
    assert [(i["sku"],i["quantity"]) for i in basket] == [("AUDIT-BOX",1)]
    failure, success = steps["Place Order"], steps["Retry Payment"]
    assert failure["order"]["payment_status"] == "failed"
    assert success["attempts"] == 2 and success["order"]["is_paid"] and not success["basket"]
    assert failure["order"]["items"] == success["order"]["items"] == basket
    assert failure["order"]["reference"] == success["order"]["reference"]
    assert steps["My Returns"]["landmark"] == "RET-101"
    assert "unavailable" in steps["/shop/orders/ORD-202"]["landmark"]
    redirects = {(r["origin"],r["destination"],r["precondition"],r["viewport"]) for r in matrix
                 if r["kind"]=="redirect" and r["conditional"] and r["result"]=="verified"}
    for size in ("desktop","phone"):
        assert ("/shop/orders","/login","signed-out",size) in redirects
        for role in ("guest","customer"):
            assert ("/shop/checkout","/shop/basket",role+"-empty",size) in redirects



def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("audit","links","collect","replay","build","review","confirmed","unresolved","rollback"))
    parser.add_argument("--edge")
    parser.add_argument("projects", type=int, nargs="+")
    args = parser.parse_args()
    if args.mode == "audit":
        if not __debug__:
            raise RuntimeError("audit requires assertions")
        report = []
        for pid in args.projects:
            folder = OUT/str(pid)
            revision = load(folder/"history.json")[-1]
            graph = load(folder/(revision+".json"))
            assert graph["project"] == pid and key({k:v for k,v in graph.items() if k!="revision"}) == revision
            rows = graph["matrix"]
            assert len({r["id"] for r in rows}) == len(rows)
            assert all(r["kind"] not in {"parent","inferred"} and r.get("evidence")
                       and r.get("observed") == r["destination"] for r in rows if r["result"]=="verified")
            if pid == 2:
                verify_merrypak(folder, graph)
            counts = graph.get("capture_counts")
            report.append(dict(project=pid, revision=revision, pages=len(graph["pages"]),
                captured=counts["verified"] if counts else None,
                controls=counts["controls"] if counts else None,
                public_by_viewport={size:sum(r.get("flow")=="public" and r["result"]=="verified"
                                              and r["viewport"]==size for r in rows) for size in ("desktop","phone")},
                public_links=sum(r.get("flow")=="public" and r["result"]=="verified" for r in rows),
                fixture_steps=sum(r.get("flow") in {"purchase","account"} and r["result"]=="verified" for r in rows),
                redirects=sum(r["kind"]=="redirect" for r in rows),
                failed=[r["id"] for r in rows if r["result"] in {"failed","blocked"}],
                unverified=len(graph["unverified"]), unexpected=len(graph["unexpected"]),
                exception_reasons=dict(Counter(r["reason"] for r in graph["exceptions"])),
                exceptions=len(graph["exceptions"]), blocked=graph["blocked"], roles=graph["roles"]))
        # A focused audit must not erase the other projects' coverage.
        audited = set(args.projects)
        report.extend(r for r in load(OUT/"summary.json", []) if r["project"] not in audited)
        save(OUT/"summary.json",report)
        print(len(audited), "graphs audited")
        return
    if args.mode == "replay" and args.projects != [2]:
        parser.error("only Merrypak has approved fixture actions")
    if args.mode in {"collect", "replay", "links"}:
        db = sqlite3.connect((ROOT/"db/settings.db").as_uri()+"?mode=ro", uri=True)
        roots = dict(db.execute("SELECT id,folder_location FROM projects WHERE deleted_at IS NULL"))
        db.close()
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                for pid in args.projects:
                    if args.mode == "links":
                        public_links(browser, pid)
                    elif args.mode == "collect":
                        collect(browser, pid, Path(roots[pid]))
                    else:
                        from merrypak_journeys import replay
                        rows = [r for flow in ("purchase","account") for r in replay(browser, Path(roots[pid]), flow, CONTROLS, OUT/"2/images")]
                        save(OUT/"2/traces.json", rows)
                        if any(r["result"] != "verified" for r in rows):
                            raise SystemExit("incomplete journey, check traces.json")
            finally:
                browser.close()
    else:
        for pid in args.projects:
            operate(OUT/str(pid), pid, args.mode, args.edge)


if __name__ == "__main__":
    main()
