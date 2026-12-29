"""Staged Pencil reconstruction. Never publishes to a board or project checkout."""
import argparse
import hashlib
import json
import os
import sqlite3
from pathlib import Path

from trace_journeys import (BASE, ROOT, PUBLIC, ORIGIN, Fixture, Job, capture,
                            inputs, load, save, specifications, sync_playwright, audit)
from distr.core.planning.layout_probe import outline_layout

OUT = BASE/"pencil-phase4"


def digest(data):
    return hashlib.sha256(json.dumps(data,sort_keys=True).encode()).hexdigest()


def collect(browser, pid, root, retry=False):
    inv, cat = inputs(pid)
    audit(BASE/f"page-states-phase2/final/{pid}", inv)
    folder = OUT/str(pid)
    folder.mkdir(parents=True,exist_ok=True)
    origin = "https://"+PUBLIC[pid] if pid in PUBLIC else ""
    if pid == 10:
        origin = "https://spoortrack.com"
    approved = set()
    for page in inv.get("templates", []):
        for spec in specifications(pid,page,origin):
            spec.setdefault("final",spec["path"])
            for size in ("desktop","phone"):
                approved.add(Job(page["id"],ORIGIN if "fixture" in spec else origin,viewport=size,**spec))
    for r in cat["results"]:
        if r["status"] != "verified":
            continue
        job = Job(**r["job"])
        if job not in approved:
            raise ValueError("Unapproved job")
        path = folder/(digest(r["job"])+".json")
        if retry and load(path,{}).get("status")=="verified":
            continue
        fixture = Fixture(root,job) if job.origin==ORIGIN else None
        try:
            result = capture(browser,job,None,{origin,ORIGIN},fixture,observe=outline_layout)
            layout = result.get("controls")
            status = result["status"]
        except ValueError:
            layout, status = None, "incomplete_layout"
        save(path,dict(job=r["job"],source=r["viewport"],layout=layout,status=status,digest=digest(layout)))
        print(pid,job.path,job.viewport,status,flush=True)


def product_dialog(browser, root, inv):
    """A product is a category state. Use only the isolated storefront and synthetic SKU."""
    from merrypak_journeys import Sandbox, PRODUCT, CATEGORY
    from distr.core.planning.state_capture import SIZES

    class Options(Sandbox):
        def respond(self, route):
            if route.request.url.split("?")[0] == ORIGIN+"/api/products/AUDIT-BOX/":
                variants = [dict(PRODUCT,sku="AUDIT-BOX-"+c.upper(),color=c,pack="1",size="Medium")
                            for c in ("Kraft","White")]
                return route.fulfill(json=dict(PRODUCT, variants=variants,
                    options=dict(colors=["Kraft","White"],sizes=["Medium"],packs=["1"])))
            return super().respond(route)

    folder = OUT/"2"
    page_id = next(p["id"] for p in inv["templates"] if p["route"]=="/category/:ids/*")
    for size, (width,height) in SIZES.items():
        context = browser.new_context(viewport=dict(width=width,height=height),service_workers="block",
                                      accept_downloads=False,reduced_motion="reduce")
        try:
            adapter = Options(root)
            context.route("**/*",adapter.respond)
            context.route_web_socket("**/*",lambda ws:None)
            page = context.new_page()
            adapter.start(page)
            page.set_default_timeout(5000)
            page.goto(ORIGIN+CATEGORY)
            page.get_by_role("button",name="View Kraft gift box",exact=True).click()
            dialog = page.get_by_role("dialog",name="Kraft gift box")
            dialog.get_by_role("combobox",name="Colour").wait_for()
            dialog.get_by_role("button",name="Add to Cart").wait_for()
            page.evaluate("document.fonts.ready")
            page.wait_for_timeout(500)
            layout = outline_layout(page)
            frame = page.screenshot(animations="disabled")
            source = hashlib.sha256(frame).hexdigest()
            (folder/(source+".png")).write_bytes(frame)
            job = dict(page_id=page_id,role="guest",state="product-dialog",viewport=size,fixture="storefront")
            save(folder/("modal-"+size+".json"),dict(job=job,source=source,layout=layout,
                                                       status="verified",digest=digest(layout)))
        finally:
            context.close()


def build(pid,mode):
    import subprocess
    from collections import defaultdict
    from distr.core.planning.open_pencil_sync import (
        compile_outline, merge_outline, outline_svg, _atomic_write_json)
    folder = OUT/str(pid)
    folder.mkdir(parents=True,exist_ok=True)
    history = load(folder/"history.json",[])
    if mode=="rollback":
        if len(history)<2:
            raise ValueError("No earlier preview revision")
        save(folder/"history.json",history[:-1])
        return
    inv,cat = inputs(pid)
    audit(BASE/f"page-states-phase2/final/{pid}",inv)
    pages = {p["id"]:p["route"] for p in inv.get("templates",[])}
    report = dict(project=pid,inventory=cat["inventory"],blocked=cat.get("blocked"),
                  scenes=[],missing=[],conflicts=[],unsupported=[],duplicates=[])
    pending, checks = [], []
    captures = []
    for r in cat["results"]:
        job = r.get("job",r)
        if r["status"]!="verified":
            report["missing"].append(dict(page=job["page_id"],state=job["state"],role=job["role"],
                                          viewport=job["viewport"],reason=r.get("reason",r["status"])))
            continue
        record = load(folder/(digest(job)+".json"))
        if not record or record["job"]!=job or record["source"]!=r["viewport"]:
            raise ValueError("Missing or stale capture")
        captures.append(record)
    if pid==2:
        for size in ("desktop","phone"):
            modal = load(folder/("modal-"+size+".json"))
            if not modal or hashlib.sha256((folder/(modal["source"]+".png")).read_bytes()).hexdigest()!=modal["source"]:
                raise ValueError("Missing dialog evidence")
            captures.append(modal)
    groups = defaultdict(list)
    for cap in captures:
        job = cap["job"]
        identity = {k:job[k] for k in ("page_id","role","state","viewport")}
        route = pages[job["page_id"]]
        if cap["status"]!="verified" or not cap["layout"]:
            report["missing"].append(dict(**identity,reason=cap["status"]))
            continue
        layout = cap["layout"]
        if digest(layout)!=cap["digest"]:
            raise ValueError("Layout digest mismatch")
        baseline, anchors, unsupported = compile_outline(layout,job["page_id"])
        if compile_outline(layout,job["page_id"])[0]!=baseline:
            raise ValueError("Unstable reconstruction")
        sid = digest(identity)[:24]
        work = folder/"working"/(sid+".pen")
        state = folder/"working"/(sid+".json")
        prior = load(state)
        incoming = digest(baseline)
        basepath = folder/"baseline"/(incoming+".pen")
        if not basepath.exists():
            _atomic_write_json(basepath,baseline)
        if digest(load(basepath))!=incoming:
            raise ValueError("Baseline changed")
        edited = load(work)
        if work.exists() and not prior:
            raise ValueError("Untracked manual scene")
        if prior:
            old = load(folder/"baseline"/(prior["base"]+".pen"))
            if digest(old)!=prior["base"] or not edited:
                raise ValueError("Missing working file or invalid base")
            scene, conflicts = merge_outline(old,edited,baseline)
        else:
            scene, conflicts = baseline,[]
        item = dict(**identity,route=route,id=sid,source=cap["source"],geometry=cap["digest"],
                    baseline=incoming,scene=digest(scene),status="candidate",unsupported=len(unsupported))
        report["scenes"].append(item)
        if conflicts:
            item["status"]="conflict"
            report["conflicts"].append(dict(id=sid,fields=conflicts))
            continue
        if unsupported:
            report["unsupported"].append(dict(id=sid,regions=unsupported))
        path = folder/"objects"/(item["scene"]+".pen")
        _atomic_write_json(path,scene)
        _atomic_write_json(folder/"anchors"/(item["geometry"]+".json"),anchors)
        svg = outline_svg(scene,layout["vh"])
        preview = path.with_suffix(".svg")
        preview.write_text(svg)
        item["preview"]=hashlib.sha256(svg.encode()).hexdigest()
        groups[digest(svg.split('data-scene="')[1].split('"',1)[1])].append(item)
        edit = pid==2 and route=="/" and job["state"]=="public-dismiss" and job["viewport"]=="desktop" and (not edited or edited==old)
        checks.append(dict(path=str(path),edit=edit))
        pending.append((work,state,scene,item,edited))
    for group in groups.values():
        if len(group)>1:
            report["duplicates"].append([i["id"] for i in group])
            for i in group:
                i["status"]="duplicate-review"
    if checks:
        run = subprocess.run(["node",str(ROOT/"scripts/pencil_reader.mjs")],input=json.dumps(checks),
                             text=True,capture_output=True,timeout=120)
        if run.returncode:
            raise ValueError(run.stderr[-1300:])
        results = json.loads(run.stdout)
        for (work,state,scene,item,edited),result in zip(pending,results,strict=True):
            if load(work)!=edited:
                raise RuntimeError("Working scene changed during verification")
            if edited!=scene:
                _atomic_write_json(work,scene)
            save(state,dict(base=item["baseline"]))
            item["objects"]=result["count"]
            if result["changes"]:
                save(folder/"roundtrip.json",result)
    revision = digest(report)
    save(folder/(revision+".json"),report)
    if not history or history[-1]!=revision:
        save(folder/"history.json",history+[revision])
    print(pid,revision,len(pending),len(report["missing"]),len(report["duplicates"]),flush=True)


def verify_previews(browser, projects):
    """Render the current revisions offline and index exact pixel matches, including across projects."""
    from collections import Counter, defaultdict
    from distr.core.planning.state_capture import SIZES
    from distr.core.planning.open_pencil_sync import outline_svg
    db = sqlite3.connect((ROOT/"db/settings.db").as_uri()+"?mode=ro", uri=True)
    try:
        names = dict(db.execute("SELECT id,name FROM projects WHERE deleted_at IS NULL"))
    finally:
        db.close()
    groups = defaultdict(list)
    index = []
    page = browser.new_page()
    try:
        for pid in projects:
            folder = OUT/str(pid)
            revision = load(folder/"history.json")[-1]
            report = load(folder/(revision+".json"))
            if digest(report) != revision or report["project"] != pid:
                raise ValueError("Unexpected revision")
            rows = []
            for item in report["scenes"]:
                if item["status"] == "conflict":
                    continue
                work = folder/"working"/(item["id"]+".pen")
                doc = load(work)
                svg = folder/"objects"/(item["scene"]+".svg")
                width, height = SIZES[item["viewport"]]
                if (digest(doc) != item["scene"] or outline_svg(doc,height) != svg.read_text()
                        or hashlib.sha256(svg.read_bytes()).hexdigest() != item["preview"]):
                    raise ValueError(f"Rebuild changed outline {work} before auditing")
                page.set_viewport_size(dict(width=width,height=height))
                page.goto(svg.as_uri())
                if page.locator("svg").first.get_attribute("data-scene") != item["scene"]:
                    raise ValueError("Unlinked thumbnail")
                png = svg.with_suffix(".png")
                frame = page.screenshot()
                pixels = hashlib.sha256(frame).hexdigest()
                if not png.exists() or frame != png.read_bytes():
                    print("New render",pid,item["id"],flush=True)
                    png.write_bytes(frame)
                row = dict(item,project=pid,working=str(work),image=str(png),png=pixels)
                groups[pixels].append(row)
                rows.append(row)
            index.append(dict(project=pid,name=names[pid],revision=revision,manifest=str(folder/(revision+".json")),
                              blocked=report["blocked"],missing=Counter(m["reason"] for m in report["missing"]),
                              conflicts=report["conflicts"],unsupported=len(report["unsupported"]),
                              templates=len({r["page_id"] for r in rows}),count=len(rows),scenes=rows))
    finally:
        page.close()
    matches = []
    for group in groups.values():
        if len(group)>1:
            matches.append([str(r["project"])+"/"+r["id"] for r in group])
            for row in group:
                row["status"] = "duplicate-review"
    for entry in index:
        withheld = [r["id"] for r in entry["scenes"] if r["status"] == "duplicate-review"]
        save(OUT/str(entry["project"])/(entry["revision"]+".matches.json"), withheld)
    save(OUT/"audit.json",dict(projects=index,unique_previews=len(groups),withheld_matches=matches))
    print(len(index),"projects",len(groups),"distinct previews",len(matches),"groups for review")


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode",choices=["retry","modal","collect","build","rollback","audit"])
    parser.add_argument("projects",type=int,nargs="+")
    args = parser.parse_args()
    if args.mode in ("collect","modal","retry","audit"):
        db = sqlite3.connect((ROOT/"db/settings.db").as_uri()+"?mode=ro",uri=True)
        roots = dict(db.execute("SELECT id,folder_location FROM projects WHERE deleted_at IS NULL"))
        db.close()
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                if args.mode == "audit":
                    return verify_previews(browser,args.projects)
                for pid in args.projects:
                    if args.mode == "modal":
                        if pid != 2:
                            parser.error("Merrypak only")
                        product_dialog(browser,Path(roots[pid]),inputs(pid)[0])
                    else:
                        collect(browser,pid,Path(roots[pid]),args.mode=="retry")
            finally:
                browser.close()
    else:
        for pid in args.projects:
            build(pid,args.mode)


if __name__ == "__main__":
    main()
