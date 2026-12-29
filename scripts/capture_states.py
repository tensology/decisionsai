"""Explicit Phase 2 batches. No automatic discovery of hosts, session reuse or board writes."""
import argparse
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from distr.core.planning.iface_shots import capture_page_state, production_url
from distr.core.planning.state_capture import Job, SIZES
from distr.core.planning.state_audit import audit
from inventory_storefront_fixture import Fixture, ORIGIN

# Reviewed public destinations only. A registered folder alone never schedules navigation.
PUBLIC = {
    1:"www.auctionnow.co.za", 2:"www.merrypak.co.za", 3:"www.tensology.com",
    4:"www.player1sport.com", 6:"www.thatshirtshow.com", 8:"www.snuza.com",
    10:"www.spoortrack.com", 12:"planmycharter.com", 14:"www.jackcat.co.za",
    17:"www.relightsa.co.za", 19:"dpp.multisnack.co.za", 20:"sternfort.co.za",
    23:"aw-online-hypnotherapy.com", 26:"loblo-sonic.co.za",
}
SAFE = set("""/ /about /accessibility /auctioneers /become-auctioneer /blog /contact /cookies
/forgot-password /guidelines /help /login /privacy /register /terms /search /support/faq
/box-finder /gift-vouchers /privacy-request /shop/basket /case-studies /cookie-policy
/data-subject-requests /ecommerce /faq /paia-manual /portfolio /privacy-policy /team
/tech-stack /terms-and-conditions /tools/cartonfit-3d /tools/document-extractor
/tools/ecommerce-cost-calculator /tools/workflow-diagnostic /what-we-offer /products
/custom-request /shipping /shop /changelog /disclaimer /gallery /pricing /software
/support /tools/lighting-calculators /services /insights /duty-of-care /about-us""".split())

RULES = {
    "/login": ("log ?in|sign in","input[type=password]"),
    "/register": ("register|create (an )?account|sign up","input"),
    "/forgot-password": ("forgot|reset|recover","input"),
    "/shop/basket": ("shopping basket|basket is empty|shopping cart","a,button"),
    "/contact": ("contact|talk to us|get in touch","a[href^='mailto:'],form,input,a[href^='tel:']"),
    "/search": ("search","input"),
    "/support/faq": ("frequently asked|faq","button,summary"),
    "/faq": ("frequently asked|faq","button,summary"),
    "/gift-vouchers": ("gift voucher","button,input"),
    "/privacy-request": ("privacy|PAIA","form,input"),
    "/box-finder": ("find a box|box finder|box size|find your box","input"),
}
MERRY = {
    "/": ("/","search by categories|custom packaging","input"),
    "/blog/:slug": ("/blog/giftvouchers","gift vouchers|giftvouchers","button,a"),
    "/packaging-for/:slug": ("/packaging-for/bakery-and-cupcake-boxes","bakery|cupcake","button,a"),
    "/:slug": ("/about-us","about (us|merrypak)|our story","a"),
    "/catalogue/:sku": ("/catalogue/JACHP20STR","star jacquard|JACHP20STR","button"),
    "/category/:ids/*": ("/category/5597-adhesives","adhesives","button"),
}
ADMIN = "/admin/commands/catalogue"
ORDERS = "/shop/orders"
BASKET = "/shop/basket"
CHECKOUT = "/shop/checkout"


def specifications(project, page, origin):
    path = page["route"]
    if project == 2:
        if path == "/login":
            yield dict(path=path,role="guest",state="fixture-login",fixture="storefront",
                       landmark="log ?in|sign in",control="input[type=password]")
        if path == ORDERS:
            yield dict(path=path, role="guest", state="signed-out", final="/login", expected="login",
                       landmark="log ?in|sign in", control="input[type=password]", consent="dismiss")
            for state, label, selector in [
                    ("orders-filled","ORD-101",'[aria-label="Orders"]'),
                    ("orders-empty","No orders yet",'input[type=search]'),
                    ("expired","My Orders",'[aria-label="Orders"]')]:
                yield dict(path=path,role="customer",state=state,fixture="storefront",landmark=label,control=selector)
            return
        if path == ADMIN:
            for role in ("staff","customer"):
                yield dict(path=path,role=role,state="catalogue-"+role,fixture="django-template",
                           expected="page" if role=="staff" else "denied",
                           landmark="Upload Catalogue",control="#validateBtn")
            return
        if path in {BASKET, CHECKOUT}:
            for role in ("guest","customer"):
                for load in ("empty","filled"):
                    empty = load=="empty"
                    yield dict(path=path,role=role,state=f"{role}-{load}",fixture="storefront",
                               final=BASKET if empty else path,
                               expected="transition" if empty and path==CHECKOUT else "page",
                               landmark="Your basket is empty" if empty else "Kraft box",
                               control="a,button" if empty or path==BASKET else "input")
            if path == CHECKOUT:
                return
        if path == "/catalogue/:sku":
            yield dict(path="/catalogue/AUDIT-BOX",role="guest",state="detail",fixture="storefront",
                       landmark="Kraft gift box",control="button")
        if path in MERRY:
            address, label, selector = MERRY[path]
            for choice in (["overlay","dismiss"] if path=="/" else ["dismiss"]):
                yield dict(path=address,role="guest",state="public-"+choice,landmark=label,
                           control=selector,consent=choice)
            return
    if not origin or path not in SAFE or page["access"] in {"customer","staff"}:
        return
    label, selector = RULES.get(path,(re.escape(path.strip("/").split("/")[-1]).replace(r"\-",r"[\s-]+"),"a,button"))
    if project==3 and path=="/case-studies":
        label, selector = "Systems built and running in production","input"
    if path=="/":
        label = re.escape(PUBLIC[project].removeprefix("www.").split(".")[0]).replace(r"\-",r".?")
        selector = "a[href],button"
        if project==3:
            label = "A system you can make your own"
        if project==1:
            label = "Launch an auction|auction confidence"
    yield dict(path=path,role="guest",state="public",landmark=label,control=selector,
               consent="dismiss" if project==2 else "clear")


def previous(folder):
    groups = defaultdict(list)
    for file in sorted(folder.glob("*.png")):
        if file.is_symlink() or not file.with_suffix(".json").is_file():
            continue
        data=json.loads(file.with_suffix(".json").read_text())
        if not data.get("url"):
            continue
        title = (data.get("controls") or {}).get("title","").lower()
        requested = urlsplit(data["url"]).path
        headings = " ".join((data.get("cues") or {}).get("headings") or []).lower()
        dest = "unproven"
        for needle, state in (("activation failed","activation-failed"),("ready to go","activation-success"),
                              ("no order reference","missing-order-reference"),("page not found","not-found"),
                              ("frequently asked","faq"),("custom packaging","home"),
                              ("password reset successful","password-reset-success"),
                              ("reset your password","password-reset"),("application submitted","application-success")):
            if needle in headings:
                dest=state
                break
        if "log in" in title or "login" in title:
            dest = "staff-login" if "admin" in title else "login"
        elif "page not found" in title:
            dest = "not-found"
        elif "shopping basket" in title:
            dest = "basket"
        elif title and "premium packaging" not in title:
            dest = "probable:"+requested
        groups[sha256(file.read_bytes()).hexdigest()].append(dict(
            file=file.name, requested=requested, destination=dest))
    for items in groups.values():
        for item in items:
            item["reason"] = ("single image" if len(items)==1 else
                              "same login wall" if item["destination"] in ("login","staff-login") else
                              "same empty basket" if item["destination"]=="basket" else
                              "same activation failure" if item["destination"]=="activation-failed" else
                              "same not-found template" if item["destination"]=="not-found" else
                              "shared fallback, destination unverified")
            item["accepted"]=False
    return groups


def save(path, data):
    temp=path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, indent=2, sort_keys=True))
    temp.replace(path)


def run(browser, inventory, root, origin, output):
    pid=inventory["project"]
    folder=output/str(pid)
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    manifest=dict(project=pid, inventory=inventory["dry_runs"][0], revision=inventory.get("revision"),
                  started=datetime.now(timezone.utc).isoformat(), published=False, results=[])
    if pid==2:
        save(folder/"previous.json",previous(root/".planning"))
    if not inventory.get("templates"):
        manifest["blocked"]=inventory["status"]
    for page in inventory.get("templates",[]):
        specs=list(specifications(pid,page,origin))
        if not specs:
            reason = ("synthetic role unavailable" if page["access"] in {"customer","staff"} else
                      "no approved origin" if not origin else "requires scoped example or safe fixture")
            for size in SIZES:
                manifest["results"].append(dict(page_id=page["id"], state=page["route"],role=page["access"],
                                                viewport=size,status="blocked",reason=reason))
        for spec in specs:
            isolated="fixture" in spec
            spec.setdefault("final",spec["path"])
            for size in SIZES:
                job=Job(page["id"], ORIGIN if isolated else origin, viewport=size, **spec)
                fixture=Fixture(root,job) if isolated else None
                result=capture_page_state(browser,job,folder/"images",allowed_origins={origin,ORIGIN},fixture=fixture)
                if "layout" in result:
                    layout=result.pop("layout")
                    key=sha256(json.dumps(layout,sort_keys=True).encode()).hexdigest()
                    (folder/"geometry").mkdir(exist_ok=True)
                    save(folder/"geometry"/(key+".json"),layout)
                    result["geometry"]=key
                manifest["results"].append(result)
                print(pid,job.path,job.state,size,result["status"],flush=True)
                assert not browser.contexts
        save(folder/"in-progress.json",manifest)
    manifest["counts"]=dict(Counter(r["status"] for r in manifest["results"]))
    manifest["ended"]=datetime.now(timezone.utc).isoformat()
    save(folder/"catalogue.json",manifest)
    save(folder/"audit.json",audit(folder,inventory))
    (folder/"in-progress.json").unlink(missing_ok=True)


def main():
    os.umask(0o077)
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("projects",type=int,nargs="+")
    parser.add_argument("--inventory",type=Path,default=Path.home()/".decisions/evidence/page-inventory-phase1")
    parser.add_argument("--output",type=Path,default=Path.home()/".decisions/evidence/page-states-phase2")
    args=parser.parse_args()
    with sqlite3.connect((ROOT/"db/settings.db").as_uri()+"?mode=ro",uri=True) as db:
        roots=dict(db.execute("SELECT id,folder_location FROM projects WHERE deleted_at IS NULL"))
    db.close()
    with sync_playwright() as pw:
        browser=pw.chromium.launch()
        try:
            for pid in args.projects:
                inv=json.loads((args.inventory/f"project-{pid}.json").read_text())
                payload={k:v for k,v in inv.items() if k not in ("scanned_at","published","dry_runs")}
                digest=sha256(json.dumps(payload,sort_keys=True).encode()).hexdigest()
                if inv["project"]!=pid or inv["dry_runs"]!=[digest,digest]:
                    raise ValueError("Invalid inventory")
                root=Path(roots[pid])
                origin=production_url(str(root))
                if pid not in PUBLIC or origin!="https://"+PUBLIC[pid]:
                    origin=""
                if pid==2 and not origin:
                    raise ValueError("Unapproved host")
                # Confirmed permanent WWW redirect. Keep straight to the canonical web origin
                # so relative styles and assets stay inside the explicit host boundary.
                if pid==10 and origin=="https://www.spoortrack.com":
                    origin="https://spoortrack.com"
                run(browser,inv,root,origin,args.output)
        finally:
            browser.close()


if __name__=="__main__":
    main()
