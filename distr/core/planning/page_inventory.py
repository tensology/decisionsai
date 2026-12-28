"""Phase 1 review projection. Each observation and board key survives reconciliation."""
from collections import defaultdict, Counter
from hashlib import sha256
import re
from urllib.parse import urlsplit, parse_qsl, urlencode

PARAM = re.compile(r"<(?:\w+:)?\w+>|\{\w+(?::\w+)?\}|:\w+|\[\w+\]")
DOC = re.compile(r"\.(?:xml|txt|json|pdf|csv|xlsx?|docx?|zip|webp|png|jpg|svg|css|js|woff2?)$", re.I)
STATE = {"page", "tab", "state", "sort", "view", "lang", "locale", "mode", "step", "filter", "category"}
SCREENS = {"screen", "admin", "destination"}


def normalize(url, host=""):
    value = urlsplit(url)
    if value.scheme not in {"", "http", "https"} or value.username:
        raise ValueError("unsupported URL")
    path = "/" + value.path.strip("/")
    pairs = [(key, val if key in STATE and re.fullmatch(r"[\w.-]{1,40}", val) else ":value")
             for key, val in parse_qsl(value.query, keep_blank_values=True)
             if not key.lower().startswith("utm_") and key.lower() not in {"gclid", "fbclid"}
             and re.fullmatch(r"[\w.-]{1,50}", key)]
    path = re.sub(r"(/(?:reset|activate|confirm|token|invite)/)(?!:)[^/]{16,}", r"\1:redacted", path)
    return value.netloc.lower() or host.lower(), path + ("?" + urlencode(sorted(pairs)) if pairs else "")


def shape(path):
    return PARAM.sub(":param", path)


def matches(route, url):
    path = route.partition("?")[0]
    parts = path.strip("/").split("/")
    regex = ""
    for part in parts:
        if part == "*":
            regex += "(?:/.*)?"
        elif part.startswith("<path:"):
            regex += "/.+"
        else:
            regex += "/" + re.escape(PARAM.sub("PLACEHOLDER", part)).replace("PLACEHOLDER", "[^/]+")
    return bool(re.fullmatch(regex, url.partition("?")[0]))


def classify(row, route, method):
    path = route.partition("?")[0].lower()
    if DOC.search(path) or path.startswith(("/feeds/", "/static/", "/media/", "/.well-known/", "/public/favicon/", "/assets/")):
        return "document"
    if re.search(r"/(callback|webhook|ipn|notify)(/|$)", path):
        return "callback"
    if row.get("kind") == "redirect" or row.get("redirect") or row.get("view") == "RedirectView":
        return "redirect"
    if path == "/*":
        return "fallback"
    if (method not in {"GET", "HEAD"} or re.search(r"^/(api(?:-auth)?|ajax|graphql|rest)(/|$)", path)
            or row.get("kind") in {"api", "endpoint"} or row.get("endpoint")):
        return "api"
    if row.get("kind") == "unknown":
        return "unconfirmed"
    if path == "/admin" or path.startswith("/admin/") or row.get("access") == "staff":
        return "admin"
    return "screen"


def reconcile(project_id, host, sources, boards, observations=()):
    buckets = defaultdict(list)
    pending, discrepancies, cards = [], list(sources["issues"]), []
    for row in [*sources["observations"], *observations]:
        try:
            domain, route = normalize(row["route"], host)
        except ValueError:
            discrepancies.append(f"{row['source']}: invalid URL")
            continue
        method = row.get("method") or "GET"
        key = (domain, method, shape(route))
        clean = dict(row, route=route)
        if row["origin"] in {"frontend", "django", "fastapi"}:
            clean["trailing_slash"] = row["route"].split("?")[0].endswith("/")
        if row.get("redirect"):
            target_host, target = normalize(row["redirect"], domain)
            clean["redirect"] = target_host + target
        if row["origin"] in {"link", "comparison", "home", "sitemap", "capture", "probe", "cms"}:
            pending.append((key, clean))
        else:
            buckets[key].append(clean)
    declared = set(buckets)
    patterns = sorted((k for k in declared if ":param" in k[2]),
                      key=lambda k: (-len(k[2].split("/")), -len(k[2]), k))
    for key, row in pending:
        if key in declared:
            buckets[key].append(row)
            continue
        candidates = [k for k in patterns if k[:2] == key[:2] and
                      any(matches(x["route"], row["route"]) for x in buckets[k][:2])]
        match = candidates[0] if candidates else None
        if match and not DOC.search(row["route"]) and not row["route"].startswith("/api/"):
            if match[2] == "/:param":
                if row["origin"] in {"home", "sitemap", "cms"}:
                    row["template"] = match[2]
            elif "?" not in row["route"]:
                for candidate in candidates:
                    if candidate == match or (candidate[2] != "/:param" and row["origin"] == "probe"):
                        buckets[candidate].append(dict(row, example=True))
                continue
        buckets[key].append(row)

    for board in boards:
        for card in board["cards"]:
            ref = dict(card, workspace=board["workspace"], board=board["board"])
            cards.append(ref)
            if not card["route"]:
                ref["disposition"] = "guidance" if card["kind"] == "guidance" else "missing route"
                continue
            domain, route = normalize(card["route"], host)
            ref["route"] = route
            key = (domain, card.get("method") or "GET", shape(route))
            buckets[key].append(dict(origin="card", **ref))

    matrix, unresolved = [], []
    diff = dict(additions=[], merges=[], removals=[], conflicts=[], preserved=[], reclassifications=[])
    for key, rows in sorted(buckets.items()):
        domain, method, pattern = key
        uid = sha256(repr((project_id, *key)).encode()).hexdigest()[:24]
        original = [r for r in rows if r["origin"] == "card"]
        declarations = [r for r in rows if r["origin"] in ("frontend", "django", "fastapi", "server", "dispatch", "registry")]
        deployed = [r for r in rows if r["origin"] in {"home", "sitemap", "cms", "probe"}]
        primary = next((r for r in declarations if r["origin"] == "frontend"),
                       next((r for r in declarations if r.get("kind") == "screen"),
                            (declarations or deployed or original or rows)[0]))
        route = primary["route"]
        kind = classify(primary, route, method)
        reasons = []
        if kind == "unconfirmed":
            reasons.append("unknown response type")
        if not declarations and kind in SCREENS:
            if deployed:
                kind = "destination"
                if not any(r.get("template") for r in rows):
                    reasons.append("no matching source")
            else:
                kind = "unconfirmed"
                reasons.append("missing source route")
        roles = {r.get("access") for r in declarations}
        access = next((x for x in ("staff", "customer", "public") if x in roles), "unknown")
        if kind == "admin" or route.startswith("/admin/"):
            access = "staff"
        if any(r["origin"] == "probe" and r.get("status") == 200 for r in rows) and access == "unknown":
            access = "public"
        if kind == "destination" and any(r.get("template") for r in rows):
            access = next((r.get("access", "unknown") for r in buckets[(domain, method, "/:param")]
                           if r["origin"] == "frontend"), "unknown")
        if "public" in roles and roles.intersection({"staff", "customer"}):
            reasons.append("conflicting guards")
        for origin in sorted({r["origin"] for r in declarations}):
            handlers = {(r.get("source"), r.get("handler"), r.get("redirect"))
                        for r in declarations if r["origin"] == origin}
            if len(handlers) > 1:
                reasons.append("conflicting " + origin + " handlers")
        if len({classify(r, route, method) for r in declarations}) > 1:
            reasons.append("conflicting route types")
        if not declarations and original:
            discrepancies.append(f"{method} {route}: board route missing from source")
        for r in rows:
            if r.get("status", 200) >= 400 or r.get("final", r["route"]) != r["route"]:
                reasons.append("runtime error or redirect")
        examples = sorted({r["route"] for r in deployed if r.get("example")})
        if pattern == "/:param":
            examples = sorted({r["route"] for k, group in buckets.items() if k[:2] == key[:2]
                               for r in group if r.get("template") == pattern})
        if ":param" in pattern and not examples and kind in SCREENS:
            reasons.append("no approved example")
        if kind in SCREENS and access == "unknown":
            reasons.append("access not verified")
        by_board = defaultdict(list)
        for card in original:
            by_board[card["workspace"]].append(card["key"])
            diff["preserved"].append([card["workspace"], card["key"], uid])
            if card["lane"] == "public" and access in ("staff", "customer"):
                diff["reclassifications"].append([card["workspace"], card["key"], route, access])
        for workspace, keys in by_board.items():
            if len(keys) > 1:
                matching = any(len({(r.get("line"), r.get("trailing_slash")) for r in declarations if r["origin"] == origin and r.get("handler")}) > 1
                               for origin in ("django", "frontend"))
                if matching and not any("conflicting" in x for x in reasons):
                    diff["merges"].append(dict(workspace=workspace, keys=keys, id=uid,
                                               reason="matching handler and normalized route, retain both keys"))
                else:
                    reasons.append("retain separate cards pending handler review")
        if reasons:
            unresolved.append(dict(id=uid, route=route, reasons=sorted(set(reasons))))
            if any("conflict" in x or "separate" in x for x in reasons):
                diff["conflicts"].append(uid)
        for board in boards:
            wid = board["workspace"]
            if wid not in by_board and kind in SCREENS:
                diff["additions"].append([wid, uid, route])
            elif wid in by_board and kind == "unconfirmed":
                diff["removals"].append([wid, uid, "review only, retain original"])
        matrix.append(dict(id=uid, host=domain, method=method, route=route, kind=kind, access=access,
                           owner=primary.get("handler") or primary.get("template"), examples=examples,
                           observations=rows))
    templates = project_templates(matrix)
    template_for = {r["id"]: r.get("template_id") for r in matrix}
    existing = {(wid, template_for[uid]) for wid, _, uid in diff["preserved"]}
    candidates = {(wid, template_for[uid]) for wid, uid, _ in diff["additions"]} - existing
    diff["additions"] = [[wid, t["id"], t["route"]] for wid in sorted({b["workspace"] for b in boards})
                         for t in templates if (wid, t["id"]) in candidates]
    diff["named_destinations"] = [x["route"] for x in matrix if x["kind"] == "destination"]
    return dict(project=project_id, templates=templates, source={k:v for k,v in sources.items() if k != "observations"},
                matrix=matrix, unresolved=unresolved, discrepancies=discrepancies, cards=cards, diff=diff,
                counts=dict(Counter(r["kind"] for r in matrix)),
                screen_count=len(templates))


def project_templates(matrix):
    """Only structural templates can become cards. Samples, aliases and UI states never do."""
    templates = {}
    canonical = {}
    registry = {}
    pages = [x for x in matrix if x["kind"] in {"screen", "admin"}]
    for page in pages:
        for row in page["observations"]:
            if row["origin"] == "probe" and row["status"] == 200 and row.get("canonical") == row["route"]:
                key = (page["host"], page["method"], page["access"], row["canonical"])
                if key not in canonical or any(r["origin"] == "frontend" for r in page["observations"]):
                    canonical[key] = page
    for page in pages:
        target = page
        for row in page["observations"]:
            if row["origin"] == "registry" and row.get("handler"):
                key = (page["host"], page["method"], page["access"], row["source"], row["handler"])
                target = registry.setdefault(key, page)
            if row["origin"] != "probe" or row["status"] != 200 or not row.get("canonical"):
                continue
            other = canonical.get((page["host"], page["method"], page["access"], row["canonical"]))
            if not other:
                continue
            handlers = {(r["source"], r["handler"]) for r in page["observations"]
                        if r["origin"] == "django" and r.get("handler")}
            same_handler = any((r.get("source"), r.get("handler")) in handlers for r in other["observations"])
            # A shared example is only evidence for overlapping patterns, never for unrelated routes.
            overlapping = (page["route"].split("/")[1] == other["route"].split("/")[1]
                           and row["route"] == row["canonical"])
            if same_handler or overlapping:
                target = other
        page["template_id"] = target["id"]
        item = templates.setdefault(target["id"], dict(id=target["id"], route=target["route"],
            host=target["host"], method=target["method"], access=target["access"], owner=target["owner"],
            routes=[], states=[], named_destinations=[]))
        item["routes"].append(page["route"])
        for row in page["observations"]:
            for overlay in row.get("overlays", []):
                if overlay not in item["states"]:
                    item["states"].append(overlay)
    for page in matrix:
        if page["kind"] != "destination":
            continue
        pattern = next((r["template"] for r in page["observations"] if r.get("template")), None)
        parent = next((p for p in pages if p["host"] == page["host"] and p["method"] == page["method"]
                       and shape(p["route"]) == pattern), None)
        if parent:
            page["template_id"] = parent["template_id"]
            templates[parent["template_id"]]["named_destinations"].append(page["route"])
    return list(templates.values())

