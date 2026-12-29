"""Read-only fidelity checks against independently pinned browser observations."""
import hashlib
import json
from collections import defaultdict
from statistics import median

FIELDS = ("page_id", "role", "state", "viewport")
ACTIONS = {"button", "input", "textarea", "select", "a"}
REGIONS = ACTIONS | set("nav header footer main aside section article form h1 h2 h3 table img dialog".split())
REQUIRED = {("/", "public-dismiss"), ("/category/:ids/*", "public-dismiss"),
            ("/catalogue/:sku", "detail"), ("/shop/basket", "guest-empty"),
            ("/shop/basket", "guest-filled"), ("/shop/checkout", "customer-filled"),
            ("/login", "public"), ("/shop/orders", "orders-filled"), ("/", "error")}
SETTINGS = dict(overlap=.85, fraction=.90, alignment=8, masks=[], scale=1, scroll=[0, 0],
                widths={"desktop": [1280, 800], "phone": [390, 844]}, version=1)


def digest(value):
    if not isinstance(value, bytes):
        value = json.dumps(value, sort_keys=True).encode()
    return hashlib.sha256(value).hexdigest()


def identity(row):
    return {k: row[k] for k in FIELDS}


def landmarks(layout):
    """Select controls and semantic regions before looking at any candidate."""
    marks = []
    siblings = defaultdict(list)
    for r in layout["records"]:
        x, y, w, h = r["r"]
        if w < 2 or h < 2 or x >= layout["vw"] or y >= layout["vh"] or x+w <= 0 or y+h <= 0:
            continue
        siblings[r["p"], y, r["t"]].append(r)
        if r["t"] in REGIONS:
            marks.append(dict(key=r["k"], tag=r["t"], box=r["r"], parent=r["p"]))
    for (_, _, tag), group in siblings.items():
        if tag in REGIONS or len(group) < 2 or min(r["r"][2] for r in group) < 64:
            continue
        for r in group:
            marks.append(dict(key=r["k"], tag=tag, box=r["r"], parent=r["p"]))
    return marks


def reference(pid, inventory, catalogue, geometry):
    routes = {p["id"]: p["route"] for p in inventory.get("templates", [])}
    rows = []
    for rec in catalogue["results"]:
        job = rec.get("job", rec)
        row = identity(job)
        route = routes[row["page_id"]]
        required = pid == 2 and (route, row["state"]) in REQUIRED
        row.update(route=route, required=required, status=rec["status"], record=digest(rec),
                   reason=rec.get("reason"), marks=[], source=None)
        if rec["status"] == "verified":
            layout = geometry(rec)
            if digest(layout) != rec["geometry"] or layout.get("truncated"):
                raise ValueError("Untrusted reference geometry")
            row.update(marks=landmarks(layout), source=rec["viewport"], size=rec["size"])
        row["split"] = "holdout" if row["state"] in ("orders-filled", "customer-filled") or digest(
            [route, row["state"]]).startswith("0") else "development"
        rows.append(row)
    if pid == 2:
        for route, state in sorted(REQUIRED):
            for viewport in SETTINGS["widths"]:
                if not any((r["route"],r["state"],r["viewport"]) == (route,state,viewport) for r in rows):
                    rows.append(dict(route=route, state=state, viewport=viewport, role="guest",
                                     page_id=next(k for k,v in routes.items() if v == route),
                                     required=True, status="missing_reference", split="holdout", marks=[], source=None))
    return dict(project=pid, inventory=catalogue["inventory"], settings=SETTINGS, rows=rows)


def intersection(a, b):
    x, y = max(a[0], b[0]), max(a[1], b[1])
    return [x, y, max(0, min(a[0]+a[2], b[0]+b[2])-x),
            max(0, min(a[1]+a[3], b[1]+b[3])-y)]


def iou(a, b):
    _, _, w, h = intersection(a, b)
    union = a[2]*a[3] + b[2]*b[3] - w*h
    return w*h/union if union > 0 else 0


def measure(ref, item, doc, anchors):
    errors, rows = [], []
    if (ref["status"] != "verified" or identity(ref) != identity(item)
            or ref["route"] != item["route"] or ref["source"] != item["source"]
            or item.get("synthetic") or item.get("themed") or item.get("status") not in ("candidate", "duplicate-review")
            or item["scene"] != digest(doc) or item["scene"] == ref["source"]):
        return dict(errors=["Identity, source or scene mismatch"])
    if not doc.get("children") or not ref["marks"]:
        return dict(errors=["Empty outline or reference"])
    width, height = SETTINGS["widths"][ref["viewport"]]
    if ref["size"] != [width, height] or doc["children"][0]["width"] != width:
        errors.append("Wrong viewport")
    nodes = {}
    viewport = [0, 0, width, height]

    def visit(node, x, y, clip):
        x, y = x+node["x"], y+node["y"]
        box = [x, y, node["width"], node["height"]]
        if node["id"] in nodes:
            errors.append("Duplicate object")
        nodes[node["id"]] = (box, intersection(box, clip), len(nodes), node)
        for child in node.get("children", []):
            visit(child, x, y, intersection(clip, box) if node.get("clip") else clip)

    visit(doc["children"][0], 0, 0, viewport)
    mapping = {a["source"]: (uid, a) for uid, a in anchors.items()}
    groups = defaultdict(list)
    for mark in ref["marks"]:
        key, tag, box = mark["key"], mark["tag"], mark["box"]
        uid, anchor = mapping.get(key, (None, {}))
        row = dict(mark, id=uid, overlap=0, error=None, issues=[])
        rows.append(row)
        if uid not in nodes or anchor.get("tag") != tag:
            row["issues"].append("Missing "+tag)
            continue
        actual, visible, position, node = nodes[uid]
        row.update(actual=actual, overlap=iou(box, actual),
                   error=max(abs(a-b) for a,b in zip(box[:2], actual[:2])))
        if node["type"] != "frame" or node.get("enabled") is False or node.get("opacity") == 0:
            row["issues"].append("Hidden or replaced region")
        expected = intersection(box, viewport)
        if not visible[2] or not visible[3] or (tag in ACTIONS and (
                visible[2]+1 < expected[2] or visible[3]+1 < expected[3])):
            row["issues"].append("Clipped or hidden "+tag)
        if tag in ACTIONS and not any(node.get(k) for k in ("children","fill","stroke")):
            row["issues"].append("Empty control")
        groups[mark["parent"],tag].append((key, position, row))
    for siblings in groups.values():
        ordered = sorted(siblings)
        if [r[1] for r in ordered] != sorted(r[1] for r in ordered):
            errors.append("Incorrect sibling order")
        for (_, _, left), (_, _, right) in zip(ordered, ordered[1:]):
            def inline(field):
                a, b = left[field], right[field]
                return abs(a[1]-b[1]) <= 2 and a[0] < b[0]
            if inline("box") != inline("actual"):
                right["issues"].append("Column count or reflow changed")
    errors.extend(issue for r in rows for issue in r["issues"])
    fraction = sum(r["overlap"] >= SETTINGS["overlap"] for r in rows)/len(rows)
    alignment = median(r["error"] for r in rows if r["error"] is not None) if groups else None
    if fraction < SETTINGS["fraction"] or alignment is None or alignment > SETTINGS["alignment"]:
        errors.append("Geometry below threshold")
    return dict(errors=sorted(set(errors)), regions=rows, sample=len(rows), fraction=fraction,
                median=alignment, worst=min(r["overlap"] for r in rows))


def decision(audit, pair, reviewer, author, verdict, note, marks):
    """A decision applies to one immutable audit and one exact pair only."""
    if not reviewer.strip() or not note.strip() or not author.strip():
        raise ValueError("Reviewer, author and findings are required")
    if reviewer.strip().casefold() == author.strip().casefold():
        raise ValueError("Independent reviewer required")
    if verdict not in {"approve", "reject", "revoke"}:
        raise ValueError("Unknown verdict")
    row = next((r for r in audit["rows"] if pair and r.get("pair") == pair), None)
    if not row:
        raise ValueError("Unknown pair")
    if verdict == "approve" and (row["status"] != "needs_review" or row["errors"]
            or not marks or set(marks) != {r["key"] for r in row["regions"]}):
        raise ValueError("Resolve every required region before approval")
    return dict(audit=digest(audit), pair=pair, reviewer=reviewer, author=author,
                verdict=verdict, note=note, marks=sorted(marks), **identity(row))

