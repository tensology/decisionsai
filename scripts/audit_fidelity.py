"""Pin browser references, audit Pencil pairs and replay saved findings offline."""
import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from distr.core.planning.fidelity import reference, digest, identity
from distr.core.planning.sitemap_overview import ROOT, read, latest

OUT = ROOT / "fidelity-phase6"


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(value, indent=2, sort_keys=True))
    temp.replace(path)


def inputs(pid):
    inv = read(ROOT / f"page-inventory-phase1/project-{pid}.json")
    folder = ROOT / f"page-states-phase2/final/{pid}"
    cat = read(folder / "catalogue.json")
    if cat["project"] != pid or cat["inventory"] != inv["dry_runs"][0]:
        raise ValueError("Stale inventory")
    return reference(pid, inv, cat, lambda r: read(folder/"geometry"/(r["geometry"]+".json")))


def freeze(pid):
    data = inputs(pid)
    folder = OUT / str(pid)
    path = folder / "reference.json"
    if path.exists() and read(path) != data:
        raise ValueError("Reference changed. Preserve the old set and select a new revision.")
    save(path, data)
    save(folder / (digest(data)+".json"), data)
    print(pid, len(data["rows"]), digest(data))


def audit(pid, page, replay=False, development=False):
    from io import BytesIO
    from PIL import Image
    from distr.core.planning.fidelity import measure
    from distr.core.planning.open_pencil_sync import outline_svg
    from collections import Counter
    folder = OUT / str(pid)
    data = read(folder/"reference.json")
    if data != inputs(pid) or read(folder/(digest(data)+".json")) != data:
        raise ValueError("Reference changed, previous decisions invalid")
    pencil = ROOT / f"pencil-phase4/{pid}"
    report = latest(pencil, 64)
    if report.get("inventory") != data["inventory"] or report.get("project") != pid:
        raise ValueError("Stale Pencil manifest")
    withheld = read(pencil/(digest(report)+".matches.json"), [])
    scenes = {digest(identity(s)): s for s in report["scenes"]}
    rows = []
    for ref in data["rows"]:
        if development and ref["split"] != "development":
            continue
        key = digest(identity(ref))
        row = dict(identity(ref), route=ref["route"], required=ref["required"], split=ref["split"],
                   source=ref["source"], status="blocked", errors=[])
        rows.append(row)
        if ref["status"] != "verified":
            row["errors"] = [ref.get("reason") or ref["status"]]
            continue
        item = scenes.get(key)
        if not item or item["status"] not in ("candidate", "duplicate-review"):
            row["errors"] = ["Missing or disputed outline"]
            continue
        path = pencil/"objects"/item["scene"]
        doc = read(path.with_suffix(".pen"))
        anchors = read(pencil/"anchors"/(item["geometry"]+".json"))
        row.update(scene=item["scene"], anchors=digest(anchors), preview=item["preview"])
        row.update(measure(ref, item, doc, anchors))
        width, height = ref["size"]
        capture = (ROOT/f"page-states-phase2/final/{pid}/images"/(ref["source"]+".png")).read_bytes()
        svg = outline_svg(doc, height)
        if (digest(capture) != ref["source"] or digest(svg.encode()) != item["preview"]
                or svg != path.with_suffix(".svg").read_text()
                or read(pencil/"working"/(item["id"]+".pen")) != doc):
            row["errors"].append("Inputs changed, rebuild required")
            continue
        page.set_viewport_size(dict(width=width,height=height))
        page.goto(path.with_suffix(".svg").as_uri())
        rendered = page.screenshot()
        row["render"] = digest(rendered)
        if rendered != path.with_suffix(".png").read_bytes() or rendered == capture:
            row["errors"].append("Changed render or self-comparison")
        if item["unsupported"] or item["id"] in withheld or item["status"] == "duplicate-review":
            row["errors"].append("Unsupported or duplicated scene")
        with Image.open(BytesIO(capture)) as a, Image.open(BytesIO(rendered)) as b:
            if a.size != b.size or a.size != (width,height):
                row["errors"].append("Viewport mismatch")
                continue
            overlay = BytesIO()
            Image.blend(a.convert("RGB"), b.convert("RGB"), .5).save(overlay, format="PNG")
        files = {"capture":capture, "outline":rendered, "overlay":overlay.getvalue()}
        row["pair"] = digest([key, row["render"], ref["source"], digest(overlay.getvalue())])
        dest = folder/"pairs"/row["pair"]
        for name, content in files.items():
            file = dest/(name+".png")
            if replay or file.exists():
                if file.read_bytes() != content:
                    raise ValueError("Changed evidence")
            else:
                dest.mkdir(parents=True, exist_ok=True)
                file.write_bytes(content)
        row["status"] = "failed" if row["errors"] else "needs_review"
    for key,item in scenes.items():
        if not any(identity(r)==identity(item) for r in data["rows"]):
            rows.append(dict(identity(item), route=item["route"], required=False, status="blocked",
                             errors=["No independent browser reference"], scene=item["scene"]))
    result = dict(project=pid, reference=digest(data), manifest=digest(report), settings=data["settings"],
                  reviewer="geometry-audit-v1", rows=rows, totals=dict(Counter(r["status"] for r in rows)))
    revision = digest(result)
    name = "development" if development else "audit"
    if replay:
        if read(folder/(name+".json")) != result or read(folder/(revision+".json")) != result:
            raise ValueError("Verdict changed")
    else:
        save(folder/(revision+".json"), result)
        save(folder/(name+".json"), result)
    print(pid, name, revision[:12], result["totals"], flush=True)
    return result


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["freeze","development","audit","replay","review"])
    parser.add_argument("projects", nargs="+", type=int)
    parser.add_argument("--decisions", type=Path, help="JSON list of pair, reviewer, author, verdict, note and marks")
    args = parser.parse_args()
    if args.action == "review" and (not args.decisions or len(args.projects) != 1):
        parser.error("Review needs one project and --decisions")
    if args.action == "freeze":
        for project in args.projects:
            freeze(project)
    else:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                page = browser.new_page()
                for project in args.projects:
                    result = audit(project, page, args.action in ("replay","review"), args.action=="development")
                    if args.action == "review":
                        from distr.core.planning.fidelity import decision
                        reviews = [decision(result, **d) for d in read(args.decisions)]
                        dest = OUT/str(project)/"reviews"/digest(result)
                        for record in reviews:
                            history = dest/(record["pair"]+".json")
                            save(history, read(history, [])+[record])
            finally:
                browser.close()

