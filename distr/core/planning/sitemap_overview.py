"""Read-only projection of existing local evidence. No imports from the capture pipeline."""
import hashlib
import json
import re
from pathlib import Path

ROOT = Path.home() / ".decisions/evidence"


def read(path, default=None):
    return json.loads(path.read_text()) if path.is_file() else default


def latest(folder, width):
    history = read(folder / "history.json", [])
    if not history or not re.fullmatch(r"[a-f0-9]{%d}" % width, str(history[-1])):
        return {}
    data = read(folder / (history[-1] + ".json"), {})
    if width == 64 and hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest() != history[-1]:
        return {}
    return data


def overview(pid, root=None):
    root = root or ROOT
    if type(pid) is not int or pid <= 0:
        raise ValueError("Invalid project")
    inv = read(root / f"page-inventory-phase1/project-{pid}.json")
    if not inv or inv["project"] != pid:
        raise LookupError("Inventory unavailable")
    version = (inv.get("dry_runs") or [None])[0]
    states = read(root / f"page-states-phase2/final/{pid}/catalogue.json", {})
    journeys = latest(root / "journeys-phase3" / str(pid), 24)
    folder = root / "pencil-phase4" / str(pid)
    pencil = latest(folder, 64)
    stale = []
    for name, data in (("States", states), ("Journeys", journeys), ("Outlines", pencil)):
        if not version or data.get("project") != pid or data.get("inventory") != version:
            stale.append(name)
            data.clear()
    pages = {p["id"]: dict(id=p["id"], route=p["route"], aliases=p.get("routes", []) + p.get("named_destinations", []),
                            access=p["access"], owner=p.get("owner"), variants=[], overlays=p.get("states", []))
             for p in inv.get("templates", [])}
    def identity(j):
        return tuple(j[k] for k in ("page_id","role","state","viewport"))
    scenes = {identity(s): s for s in pencil.get("scenes", [])}
    withheld = set(read(folder / (hashlib.sha256(json.dumps(pencil, sort_keys=True).encode()).hexdigest()
                                   + ".matches.json"), []))
    records = list(states.get("results", []))
    for s in scenes.values():
        if s["state"] == "product-dialog" and pid == 2:
            records.append(dict(job=s, status="verified", viewport=s["source"], modal=True))
    for r in records:
        job = r.get("job", r)
        page = pages.get(job["page_id"])
        if not page:
            continue
        row = dict(role=job["role"], state=job["state"], viewport=job["viewport"],
                   status=r["status"], reason=r.get("reason"), final=r.get("final"))
        page["variants"].append(row)
        if r["status"] != "verified":
            continue
        row["capture"] = r["viewport"]
        row["fixture"] = bool(job.get("fixture") or r.get("modal"))
        scene = scenes.get(identity(job))
        if scene:
            if scene["source"] != row["capture"]:
                row["warning"] = "Stale outline"
            elif scene["status"] == "conflict":
                row["warning"] = "Edit conflict"
            else:
                row["outline"] = scene["scene"]
                row["pencil"] = scene["scene"]
                if scene["unsupported"]:
                    row["warning"] = "Unsupported regions"
                elif scene["id"] in withheld or scene["status"] != "candidate":
                    row["warning"] = "Duplicate under review"
    technical, transitions, legacy = [], [], []
    for m in inv.get("matrix", []):
        entry = {k: m.get(k) for k in ("id","route","kind","method","owner","template_id")}
        if m["kind"] == "redirect":
            entry["destination"] = next((o["redirect"] for o in m["observations"] if o.get("redirect")), "")
            transitions.append(entry)
        elif m["kind"] in ("unconfirmed", "fallback", "legacy"):
            legacy.append(entry)
        elif not m.get("template_id"):
            technical.append(entry)
    links = []
    for e in journeys.get("matrix", []):
        detail = journeys.get("menus", {}).get(e.get("menu"))
        if detail:
            e = dict(e, action=detail.get("action"), destination=detail.get("destination"))
        if e.get("destination") in (None, "unmapped") and e.get("result") != "verified":
            continue
        link = {k:e.get(k) for k in ("id","origin","destination","action","role","kind","viewport",
                                      "result","precondition","flow","observed","scope")}
        if e["id"] in journeys.get("invalidated", []):
            link["result"] = "stale"
        elif link["result"] == "verified" and not e.get("evidence"):
            link["result"] = "unverified"
        links.append(link)
    removed = {row[1] for row in (inv.get("diff") or {}).get("removals", [])}
    for entry in legacy:
        if entry["id"] in removed:
            entry["kind"] = "legacy"
    return dict(project=pid, name=inv.get("name"), version=version, stale=stale,
                pages=list(pages.values()), technical=technical, legacy=legacy, links=links,
                transitions=transitions, unresolved=inv.get("unresolved", []), status=inv.get("status"))


def evidence_image(pid, key, root=None):
    root = root or ROOT
    if not re.fullmatch("[a-f0-9]{64}", key):
        raise LookupError("Invalid capture")
    for page in overview(pid, root)["pages"]:
        for v in page["variants"]:
            if v.get("capture") == key:
                folder = (root / "pencil-phase4/2" if pid == 2 and v["state"] == "product-dialog"
                          else root / f"page-states-phase2/final/{pid}/images")
                file = folder / (key + ".png")
            elif v.get("outline") == key:
                file = root / f"pencil-phase4/{pid}/objects/{key}.png"
            else:
                continue
            data = file.read_bytes()
            if not data.startswith(b"\x89PNG\r\n\x1a\n") or (v.get("capture") == key and hashlib.sha256(data).hexdigest() != key):
                raise ValueError("Changed capture")
            return data
    raise LookupError("Unlisted capture")
