"""Role-scoped journey evidence. Never promote declarations to replay results."""
from collections import Counter, defaultdict, deque
from hashlib import sha256
import json
import re
import time


def key(value):
    return sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()[:24]


class Budget:
    def __init__(self, depth=24, visits=3, seconds=60):
        self.remaining = depth
        self.visits = visits
        self.until = time.monotonic() + seconds
        self.seen = Counter()

    def enter(self, state):
        if self.until <= time.monotonic():
            return "time_limit"
        if self.remaining <= 0:
            return "depth_limit"
        if self.seen[state] >= self.visits:
            return "visit_limit"
        self.seen[state] += 1
        self.remaining -= 1
        return ""


def stop_reason(control):
    if control["target"] == "external":
        return "external"
    if re.search(r"delete|remove|destroy|cancel|logout|log out|sign out|clear all|unsubscribe",
                 control["name"]+" "+control["target"], re.I):
        return "destructive"
    if control["ambiguous"]:
        return "ambiguous"
    if control["disabled"]:
        return "disabled"
    return "not_approved"


def reachable(edges, entries, role):
    links = defaultdict(set)
    for edge in edges:
        if (edge["result"] == "verified" and edge["role"] == role
                and edge.get("after_role", role) == role and edge.get("observed") == edge["destination"]
                and edge["kind"] not in {"parent", "inferred"} and edge.get("control_role") != "open"):
            links[edge["origin"]].add(edge["destination"])
    found = set(entries)
    queue = deque(entries)
    while queue:
        for target in links[queue.popleft()] - found:
            found.add(target)
            queue.append(target)
    return sorted(found)


def compile_graph(inv, catalogue, captures, traces, previous=None):
    pid = inv["project"]
    pages = {p["id"]: p["route"] for p in inv.get("templates", [])}
    routes = set(pages.values())
    entries = {"/", "/login", "/account", "/account/profile", "/admin"} & routes
    menus, matrix, exceptions = {}, [], []
    states = defaultdict(set)
    views = defaultdict(set)
    observed = {key(c["job"]): c for c in captures}
    for record in catalogue["results"]:
        job = record.get("job", record)
        src = pages[job["page_id"]]
        base = dict(origin=src, role=job["role"], precondition=job["state"],
                    viewport=job["viewport"], evidence=record.get("viewport") if "job" in record else None)
        status = record["status"]
        if status in {"transition", "login_transition"}:
            matrix.append(dict(base, kind="redirect", conditional=True, action="open", result="verified",
                               destination=record["final"], observed=record["final"], scope=job["fixture"]))
            continue
        if status != "verified":
            exceptions.append(dict(base, reason=record.get("reason", status), status=status,
                                   observed=record.get("final")))
            continue
        capture = observed.get(key(job))
        if not capture or capture["status"] != "verified" or capture["evidence"] != base["evidence"]:
            exceptions.append(dict(base, reason="missing or changed capture", status="unverified"))
            continue
        states[job["role"]].add(src)
        views[job["role"], job["viewport"]].add(src)
        for control in capture["controls"]:
            name = control["name"]
            selector = None if control["ambiguous"] else control["role"]+"="+name
            detail = dict(action=name or "(unnamed)", control_role=control["role"], selector=selector,
                          destination=control["target"] or None, kind=control["kind"])
            row = dict(base, **detail, scope=job["fixture"], result="unverified", observed=None,
                       reason=stop_reason(control))
            if row["kind"] == "menu":
                menu = key(detail)
                menus[menu] = detail
                row["menu"] = menu
                for field in ("action", "control_role", "selector"):
                    del row[field]
            matrix.append(row)
    # Hierarchy is derived separately from navigation and journeys, never guessed
    # from URL prefixes and never mixed into the journey matrix.
    # Map a concrete example back to its template before computing reachability.
    paths = {c["job"]["path"]: pages[c["job"]["page_id"]] for c in captures}
    for trace in traces:
        row = dict(trace)
        if row.get("scope") == "public":
            for field in ("origin", "destination", "observed"):
                if field in row:
                    row[field] = paths.get(row[field], row[field])
            for candidate in matrix:
                if all(candidate.get(k) == row.get(k) for k in
                       ("origin", "destination", "viewport", "role", "kind", "precondition")):
                    detail = menus.get(candidate.get("menu"), candidate)
                    if (candidate.get("reason") == "not_approved"
                            and candidate.get("scope") == "public"
                            and detail.get("selector") == row["selector"]
                            and row.get("source") == candidate["evidence"]):
                        matrix.remove(candidate)
                        break
            else:
                row.update(result="failed", reason="control removed or changed")
        matrix.append(row)
    traces = [row for row in matrix if "flow" in row]
    repeats = Counter()
    for row in matrix:
        signature = key([pid, row])
        row["id"] = key([signature, repeats[signature]])
        repeats[signature] += 1
    current = {r["id"] for r in matrix}
    invalidated = []
    if previous:
        if previous["project"] != pid:
            raise ValueError("wrong previous project")
        invalidated = [r["id"] for r in previous["matrix"] if r["id"] not in current
                       and r["result"] == "verified"]
    roles = {}
    for trace in traces:
        if trace["result"] == "verified":
            states[trace["role"]].add(trace["origin"])
            states[trace["after_role"]].add(trace["destination"])
            views[trace["role"], trace["viewport"]].add(trace["origin"])
            views[trace["after_role"], trace["viewport"]].add(trace["destination"])
    for role in sorted({"guest", "customer", "staff"} | set(states)):
        starts = sorted(entries & states[role])

        # Do not stitch a phone-only second step onto a desktop-only first step.
        by_viewport = {}
        for (who, size), screens in sorted(views.items()):
            if who != role:
                continue
            same_view = [r for r in matrix if r.get("viewport") == size]
            roots = sorted(entries & screens)
            paths = reachable(same_view, roots, role)
            by_viewport[size] = dict(entries=roots, reached=paths, unreachable=sorted(screens-set(paths)))
        reached = sorted({route for v in by_viewport.values() for route in v["reached"]})
        exits = {r["origin"] for r in matrix if r["role"] == role and r["result"] == "verified"
                 and r["origin"] != r["destination"] and r.get("control_role") != "open"}
        roles[role] = dict(viewports=by_viewport, entries=starts, reached=reached, unreachable=sorted(states[role]-set(reached)),
                           no_verified_exit=sorted(states[role]-exits))
    graph = dict(capture_counts=dict(verified=sum(c["status"]=="verified" for c in captures),
                                     controls=sum(len(c["controls"]) for c in captures)),
                 project=pid, inventory=catalogue["inventory"], pages=sorted(routes), menus=menus,
                 matrix=matrix, roles=roles, exceptions=exceptions, invalidated=invalidated,
                 unverified=[r["id"] for r in matrix if r["result"] in {"unverified","failed","blocked"}],
                 unexpected=[r for r in exceptions if r["status"] == "unexpected_destination"] +
                            [r for r in traces if r.get("reason") == "unexpected_redirect"],
                 blocked=catalogue.get("blocked") or (None if routes else "no page templates"))
    graph["revision"] = key(graph)
    return graph


def project_edges(graph, reviews=None):
    reviews = reviews or {}
    for row in graph["matrix"]:
        detail = graph["menus"].get(row.get("menu"), row)
        target = detail["destination"]
        if target not in graph["pages"]:
            continue
        verified = row["result"] == "verified" and row.get("observed") == target and bool(row.get("evidence"))
        yield dict(src="screen:"+row["origin"], dst="screen:"+target, kind=row["kind"],
                   id=row["id"], source=row.get("evidence"), method="runtime" if verified else "inferred",
                   uncertain=not verified, review=reviews.get(row["id"]), role=row["role"],
                   precondition=row["precondition"], action=detail["action"])


def hierarchy_edges(graph):
    """Parent edges derived from navigation and journey evidence only, cycle-safe.

    Starts at Home ("/") when present; pages unreachable from Home stay roots so
    disconnected pages are never given an invented parent.
    """
    pages = set(graph.get("pages") or [])
    if not pages:
        return []
    adjacency = defaultdict(set)
    for row in sorted(graph.get("matrix", []), key=lambda item: str(item.get("id") or "")):
        if row.get("kind") in {"parent", "inferred", "redirect", "gate"}:
            continue
        if row.get("result") in {"failed", "blocked", "unverified"}:
            continue
        origin = row.get("origin")
        destination = row.get("destination") or row.get("observed")
        if origin in pages and destination in pages and origin != destination:
            adjacency[origin].add(destination)
    roots = ["/"] if "/" in pages else sorted(pages)
    seen = set(roots)
    queue = deque(roots)
    parent_of = {}
    while queue:
        current = queue.popleft()
        for target in sorted(adjacency.get(current, ())):
            if target in seen:
                continue
            seen.add(target)
            parent_of[target] = current
            queue.append(target)
    return [
        {"from": parent_of[child], "to": child, "kind": "parent", "label": "navigation hierarchy"}
        for child in sorted(parent_of)
    ]
