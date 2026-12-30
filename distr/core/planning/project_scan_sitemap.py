"""HTML sitemap builder extracted from project_scan.py."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse


def _captured_route_meta(root: Path, normalize_route) -> dict[str, dict[str, Any]]:
    """Read lightweight capture metadata (route -> health/url) from planning/ or .planning/."""
    found: dict[str, dict[str, Any]] = {}
    for directory in (root / ".planning", root / "planning"):
        if not directory.is_dir() or directory.is_symlink():
            continue
        for meta in sorted(directory.glob("*.json")):
            if meta.name in {"iface-layout.json", "capture-config.json"}:
                continue
            try:
                data = json.loads(meta.read_text(encoding="utf-8"))
            except (OSError, ValueError, UnicodeError):
                continue
            if not isinstance(data, dict) or not data.get("url"):
                continue
            route = normalize_route(urlparse(str(data["url"])).path or "/")
            found.setdefault(route, data)
    return found



_REACT_SUFFIXES = {".js", ".jsx", ".ts", ".tsx", ".vue", ".svelte"}


def _react_route_rows(root: Path) -> list[dict[str, Any]]:
    """Declared React/Vue/Svelte routes, from router tables and page files.

    Uses the existing front-end route inventory (tree-sitter) so nested ``<Route>``
    trees and ``createBrowserRouter`` object tables compose their parent paths.
    Falls back to the component scan when a project has no router table.
    """
    if not root.is_dir():
        return []
    from distr.core.planning import inventory_sources
    from distr.core.planning.project_scan import _normalize_route, _source_files_python

    rows: list[dict[str, Any]] = []
    issues: list[str] = []
    files = 0
    for path in _source_files_python(root):
        if path.suffix.lower() not in _REACT_SUFFIXES or path.name.endswith((".min.js", ".d.ts")):
            continue
        files += 1
        if files > 600:
            break
        try:
            data = path.read_bytes()[:400_000]
        except OSError:
            continue
        try:
            inventory_sources.frontend(path, data, path.relative_to(root).as_posix(), rows, issues)
        except Exception:  # noqa: BLE001 - unparsable component is not a page
            continue

    found: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row.get("origin") != "frontend":
            continue
        raw = str(row.get("route") or "")
        if not raw.startswith("/"):
            continue
        route = _normalize_route(raw)
        if route.startswith(("/api", "/static")) or route in found:
            continue
        if row.get("kind") in {"api", "endpoint"}:
            continue
        source = str(row.get("source") or "")
        suffix = Path(source).suffix.lower()
        framework = {".vue": "vue", ".svelte": "svelte"}.get(suffix, "react")
        found[route] = {
            "route": route,
            "handler": str(row.get("handler") or ""),
            "source": source,
            "line": row.get("line"),
            "framework": framework,
        }

    if not found:
        from distr.core.planning.project_scan import scan_react_pages

        try:
            scanned = scan_react_pages(root, cues=False)
        except Exception:  # noqa: BLE001
            scanned = []
        for item in scanned:
            route = _normalize_route(str(item.get("url") or ""))
            if not route or route.startswith(("/api", "/static")) or route in found:
                continue
            source = str(item.get("source") or "")
            suffix = Path(source).suffix.lower()
            framework = {".vue": "vue", ".svelte": "svelte"}.get(suffix, "react")
            found[route] = {
                "route": route,
                "handler": str(item.get("view") or item.get("name") or ""),
                "source": source,
                "line": 1,
                "framework": framework,
            }
    return [found[route] for route in sorted(found)]

def build_html_sitemap(project_root: Path | str, *, _python_routes: dict | None = None) -> dict[str, Any]:
    """Build source-backed HTML pages, keeping JSON and action endpoints out of the sitemap."""
    from distr.core.planning.project_scan import _JOURNEY_LABEL, _MAX_SITEMAP_NODES, _SCAFFOLD_NAME, _SITEMAP_STATUSES, _SITEMAP_VERSION, _add_edge, _coverage, _is_junk_page, _is_login_page, _is_partial_template, _limitation_affects_pages, _looks_like_endpoint, _normalize_route, _parent_route, _parse_url_maps, _parse_views, _resolve_template_key, _route_matches, _stack_summary, _template_index, _template_links, _title, _unique_id, classify_auth_zone, iter_sitemap_sources
    from distr.core.planning.iface_shots import load_capture_config, resolve_concrete_route
    root = Path(project_root).expanduser().resolve()
    files = iter_sitemap_sources(root) if root.is_dir() else []
    urls = _parse_url_maps(files, root)
    views = _parse_views(files, root)
    templates = _template_index(files, root)
    if _python_routes is None:
        from distr.core.planning.python_routes import inventory_fastapi_routes
        _python_routes = inventory_fastapi_routes(root, [path for path in files if path.suffix == '.py'])
    seen_python_pages = set()
    for row in _python_routes['pages']:
        route = _normalize_route(re.sub(r'\{([A-Za-z_]\w*)(?::[^}]+)?\}', r':\1', row['route']))
        template = row.get('template') or ((row.get('templates') or [''])[0])
        key = (route, template)
        if key in seen_python_pages:
            continue
        seen_python_pages.add(key)
        identity = f"fastapi:{row['source']}:{row['line']}:{row['handler']}"
        template_path = Path(template) if template else None
        label = template_path.stem if template_path else row['handler'].rsplit('.', 1)[-1]
        if template_path and label == 'index':
            label = template_path.parent.name or 'Home'
        views[identity] = {'name': row['handler'], 'kind': 'function', 'template': template,
                           'explicit_template': bool(template), 'auth': False, 'auth_known': False,
                           'conditional': bool(row.get('conditional')),
                           # HTML built in the handler itself (inline string or a file it reads).
                           'inline_html': row.get('kind') == 'html' and not template and not row.get('templates') and not row.get('dynamic_template'),
                           'source': row['source'], 'line': row['line']}
        urls.append({'route': route, 'url_name': label, 'view': identity, 'source': row['source'],
                     'line': row['line'], 'declared_route': row['route'], 'methods': row['methods']})
    extended_by: dict[str, int] = {}
    included_by: dict[str, int] = {}
    for item in templates.values():
        parent = _resolve_template_key(item["extends"], templates) if item["extends"] else None
        if parent:
            extended_by[parent] = extended_by.get(parent, 0) + 1
        for include in item["includes"]:
            key = _resolve_template_key(include, templates)
            if key:
                included_by[key] = included_by.get(key, 0) + 1

    rendered_keys: set[str] = set()
    for view in views.values():
        key = _resolve_template_key(view["template"], templates) if view["template"] else None
        if key:
            rendered_keys.add(key)

    scaffolding: list[dict[str, str]] = []
    used_ids: set[str] = set()
    for key, item in sorted(templates.items()):
        rendered = key in rendered_keys
        scaffold = (not rendered) and (
            bool(_SCAFFOLD_NAME.search(key)) or extended_by.get(key, 0) > 0 or included_by.get(key, 0) > 0
        )
        if not scaffold:
            continue
        scaffolding.append(
            {
                "id": _unique_id("scaffold", key, used_ids),
                "kind": "base_template",
                "label": Path(key).name,
                "path": item["path"],
                "template": key,
                "status": "verified",
            }
        )
    scaffold_templates = {item["template"] for item in scaffolding}

    pages: list[dict[str, Any]] = []
    endpoints: list[dict[str, Any]] = []
    for row in urls:
        view = views.get(row["view"])
        template_name = view["template"] if view else ""
        explicit = bool(view and view.get("explicit_template") and template_name)
        inferred = False
        view_name = str(row.get("view") or "")
        route_name = str(row.get("route") or "")
        endpoint_by_kind = _looks_like_endpoint(
            view_name,
            route_name,
            methods=row.get("methods"),
            view_meta=view,
        )
        if endpoint_by_kind:
            # An endpoint is not a page. Stencilling it produced a blank box with
            # "No fields or sections were found", which is noise, not a gap.
            endpoints.append({
                "route": row["route"], "url_name": row["url_name"], "view": row["view"],
                "source": row["source"], "line": row.get("line"),
                "declared_route": row.get("declared_route", row["route"]),
                "methods": row.get("methods"),
            })
            continue
        if view and not template_name:
            guessed = _resolve_template_key(f"{row['view']}.html", templates)
            if guessed:
                template_name = guessed
                inferred = True
        template_key = _resolve_template_key(template_name, templates) if template_name else None
        if template_key in scaffold_templates:
            template_key = None
        if view and view.get('conditional'):
            # Registered behind a condition (optional router): a real page when its markup is known.
            status = 'inferred' if (template_key or view.get('inline_html')) else 'incomplete'
        elif view and view.get('inline_html'):
            status = 'inferred'
        elif view and template_name and template_key is None:
            status = "missing"
        elif view and template_key and not inferred:
            status = "verified"
        elif view and template_key and inferred:
            status = "inferred"
        elif view or template_key:
            status = "incomplete"
        else:
            status = "missing"
        pages.append(
            {
                "route": row["route"],
                "url_name": row["url_name"],
                "view": row["view"],
                "template": template_key or template_name,
                "template_found": bool(template_key),
                "status": status,
                "auth": bool(view and view.get("auth")),
                "view_meta": view or {},
                "source": row["source"],
                'line': row.get('line'),
                'declared_route': row.get('declared_route', row['route']),
                'methods': row.get('methods'),
            }
        )

    # Partial/fragment templates are not pages, and duplicate URL rows for the same
    # normalized route collapse to one deterministic survivor. Keep every alias name
    # so {% url %} tokens and endpoint parents still resolve to the survivor.
    pages = [
        page for page in pages
        if not _is_partial_template(str(page.get("template") or ""))
    ]
    grouped_pages: dict[str, list[dict[str, Any]]] = {}
    for page in pages:
        grouped_pages.setdefault(_normalize_route(page["route"]), []).append(page)
    deduped_pages: list[dict[str, Any]] = []
    route_aliases: dict[str, list[str]] = {}
    status_rank = {"verified": 0, "inferred": 1, "incomplete": 2, "missing": 3}
    for route_key, group in grouped_pages.items():
        group.sort(key=lambda item: (
            status_rank.get(str(item.get("status") or ""), 9),
            len(str(item.get("url_name") or "")),
            str(item.get("url_name") or ""),
            str(item.get("view") or ""),
        ))
        survivor = dict(group[0])
        aliases = [str(item.get("url_name") or "") for item in group if item.get("url_name")]
        route_aliases[route_key] = list(dict.fromkeys(aliases))
        deduped_pages.append(survivor)
    pages = deduped_pages

    # React/Vue/Svelte routes are pages too, alongside any server-rendered pages.
    from distr.core.planning.project_scan import _slugify
    seen_page_routes = {_normalize_route(page["route"]) for page in pages}
    for row in _react_route_rows(root):
        route = row["route"]
        if route in seen_page_routes:
            continue
        seen_page_routes.add(route)
        handler = row.get("handler") or ""
        slug_source = handler or ("" if route == "/" else route.strip("/").replace("/", "-").replace(":", ""))
        slug = _slugify(slug_source) if slug_source else "home"
        if not slug:
            slug = "home" if route == "/" else "page"
        pages.append(
            {
                "route": route,
                "url_name": slug,
                "view": handler,
                "template": "",
                "template_found": False,
                "status": "verified",
                "auth": False,
                "view_meta": {"source": row.get("source") or "", "line": row.get("line"), "name": handler},
                "source": row.get("source") or "",
                "line": row.get("line"),
                "declared_route": route,
                "methods": ["GET"],
                "framework": row.get("framework") or "react",
            }
        )

    template_users: dict[str, list[int]] = {}
    for index, page in enumerate(pages):
        if page["template_found"]:
            template_users.setdefault(page["template"], []).append(index)

    nodes: list[dict[str, Any]] = []
    page_ids: dict[int, str] = {}
    template_node_ids: dict[str, str] = {}
    by_name: dict[str, str] = {}
    by_route: dict[str, str] = {}

    captured_meta = _captured_route_meta(root, _normalize_route) if root.is_dir() else {}
    capture_cfg = load_capture_config(str(root)) if root.is_dir() else {}
    sample_params = capture_cfg.get("sample_params") or {}
    harvested_routes = capture_cfg.get("harvested_routes") or {}

    for index, page in enumerate(pages):
        if len(nodes) >= _MAX_SITEMAP_NODES:
            break
        node_id = _unique_id("page", page["url_name"] or page["route"], used_ids)
        page_ids[index] = node_id
        normalized_route = _normalize_route(page["route"])
        by_name.setdefault(page["url_name"], node_id)
        for alias in route_aliases.get(normalized_route, []):
            by_name.setdefault(alias, node_id)
        by_route.setdefault(page["route"], node_id)
        by_route.setdefault(normalized_route, node_id)
        route_str = page["route"]
        sample_route = ""
        if ":" in route_str:
            sample_route = resolve_concrete_route(
                route_str,
                sample_params=sample_params,
                harvested_routes=harvested_routes,
            )
            if not sample_route:
                for concrete in sorted(captured_meta):
                    if _route_matches(route_str, concrete):
                        sample_route = concrete
                        break
        cap = captured_meta.get(sample_route or route_str)
        cap_health = cap.get("health") if isinstance(cap, dict) and isinstance(cap.get("health"), dict) else {}
        is_live = bool(cap) and not bool(cap_health.get("redirected_to_login")) and int(cap_health.get("status_code") or 200) < 400
        status_val = page["status"] if page["status"] in _SITEMAP_STATUSES else "incomplete"
        reality = "live" if is_live else ("planned" if status_val == "missing" else "code")
        view_meta = page["view_meta"] or {}
        source_file = str(view_meta.get("source") or page["source"] or "")
        source_line = view_meta.get("line") if view_meta.get("line") is not None else page.get("line")
        auth_zone = classify_auth_zone(
            route_str,
            view_meta=view_meta,
            template=page["template"],
            url_name=page["url_name"],
            auth=page["auth"],
        )
        nodes.append(
            {
                "id": node_id,
                "kind": "page",
                "label": _title(page["url_name"] or page["route"].strip("/") or "home"),
                "route": route_str,
                "template": page["template"],
                "view": page["view"],
                "url_name": page["url_name"],
                "status": status_val,
                "auth": page["auth"],
                "auth_zone": auth_zone,
                "reality": reality,
                "source_file": source_file,
                "source_line": source_line,
                "sample_route": sample_route,
                "actions": [],
                'auth_known': view_meta.get('auth_known', True),
                'source': page['source'],
                'line': page.get('line'),
                'declared_route': page['declared_route'],
                'methods': page.get('methods'),
            }
        )

    # Connected pages consume the budget before unconnected template stubs.
    for key, users in sorted(template_users.items()):
        if len(nodes) >= _MAX_SITEMAP_NODES:
            break
        if len(users) < 2 or _is_partial_template(key):
            continue
        node_id = _unique_id("template", key, used_ids)
        template_node_ids[key] = node_id
        nodes.append(
            {
                "id": node_id,
                "kind": "page_template",
                "label": _title(Path(key).stem),
                "route": "",
                "template": key,
                "view": "",
                "url_name": "",
                "status": "verified",
                "auth": False,
            }
        )
    for key, item in sorted(templates.items()):
        if (key in scaffold_templates or key in template_node_ids or key in template_users
                or _is_partial_template(key)):
            continue
        # An unwired template (admin partials, unused includes) is scaffolding,
        # not a missing page. Treating them as incomplete nodes made every real
        # project look like a partial map.
        scaffolding.append(
            {
                "id": _unique_id("scaffold", key, used_ids),
                "kind": "unused_template",
                "label": Path(key).name,
                "path": item["path"],
                "template": key,
                "status": "verified",
            }
        )
        scaffold_templates.add(key)

    nodes = [node for node in nodes if node.get("kind") != "page" or node.get("route")]
    source_node_count = len(nodes)
    template_candidates = {key for key, users in template_users.items() if len(users) > 1}
    template_candidates.update(key for key in templates if key not in scaffold_templates and key not in template_users)
    omitted_node_count = max(0, len(pages) + len({key for key, users in template_users.items() if len(users) > 1}) - source_node_count)

    def resolve_target(token: str) -> str | None:
        cleaned = str(token or "").strip()
        if not cleaned:
            return None
        if cleaned.startswith("/"):
            normalized = _normalize_route(cleaned)
            if normalized in by_route:
                return by_route[normalized]
            for route, node_id in by_route.items():
                if _route_matches(route, normalized):
                    return node_id
            return None
        return by_name.get(cleaned)

    def ensure_missing(token: str) -> str | None:
        if len(nodes) >= _MAX_SITEMAP_NODES:
            return None
        if _is_junk_page(token if str(token or "").startswith("/") else "", token):
            return None   # placeholder / vendored-admin link target: not a page
        existing = resolve_target(token)
        if existing:
            return existing
        label = token if token.startswith("/") else _title(token)
        node_id = _unique_id("missing", token, used_ids)
        route = _normalize_route(token) if token.startswith("/") else ""
        nodes.append(
            {
                "id": node_id,
                "kind": "page",
                "label": label,
                "route": route,
                "template": "",
                "view": "",
                "url_name": "" if token.startswith("/") else token,
                "status": "missing",
                "auth": False,
            }
        )
        if route:
            by_route.setdefault(route, node_id)
        elif token:
            by_name.setdefault(token, node_id)
        return node_id

    edges: list[dict[str, str]] = []
    edge_seen: set[tuple[str, str, str]] = set()
    for key, node_id in template_node_ids.items():
        for index in template_users.get(key, []):
            _add_edge(edges, edge_seen, node_id, page_ids.get(index, ""), "parent", key)
    for index, page in enumerate(pages):
        template_key = page["template"] if page["template_found"] else ""
        item = templates.get(template_key)
        if not item:
            continue
        extends = _resolve_template_key(item["extends"], templates) if item["extends"] else None
        if extends and extends in template_node_ids and index in page_ids:
            _add_edge(edges, edge_seen, template_node_ids[extends], page_ids[index], "parent", extends)
        for target, label in _template_links(item["text"]):
            kind = "journey" if _JOURNEY_LABEL.search(label or "") else "navigation"
            destination = resolve_target(target[1]) or ensure_missing(target[1] if target[0] == "name" else target[1])
            if index in page_ids:
                _add_edge(edges, edge_seen, page_ids[index], destination or "", kind, label)

    login_ids = [page_ids[index] for index, page in enumerate(pages) if _is_login_page(page) and index in page_ids]
    for index, page in enumerate(pages):
        view = page["view_meta"]
        source = page_ids.get(index, "")
        if not source or not view:
            continue
        for token in view.get("success") or []:
            _add_edge(edges, edge_seen, source, ensure_missing(token) or "", "success", token)
        for token in view.get("failure") or []:
            _add_edge(edges, edge_seen, source, ensure_missing(token) or "", "failure", token)
        for token in view.get("redirects") or []:
            _add_edge(edges, edge_seen, source, ensure_missing(token) or "", "redirect", token)
        if page["auth"] and login_ids and source not in login_ids:
            for login_id in login_ids:
                _add_edge(edges, edge_seen, login_id, source, "auth", "authentication boundary")

    # Hierarchy comes from actual navigation, section structure and journeys, never URL prefixes.
    node_by_id = {n["id"]: n for n in nodes if n.get("id")}

    try:
        from distr.core.planning import flow_map, plan_store

        captured = flow_map.captured_pages(root) if root.is_dir() else {}
        screens = [
            {"id": str(node.get("id") or ""), "route": str(node.get("route") or "")}
            for node in nodes if node.get("id") and node.get("route")
        ]
        fresh_edges = flow_map.sitemap_edges(captured, screens) if captured else []
        stored_edges = plan_store.stored_flow_map(root) if root.is_dir() else []
        valid_ids = {str(node.get("id")) for node in nodes if node.get("id")}
        for edge in plan_store.merge_flow_map(stored_edges, fresh_edges, valid_ids=valid_ids):
            _add_edge(
                edges,
                edge_seen,
                edge["from"],
                edge["to"],
                edge["kind"],
                edge.get("label", ""),
            )
    except Exception:  # noqa: BLE001 - captured flow evidence is optional
        pass

    page_id_by_route: dict[str, str] = {}
    for node in nodes:
        if node.get("kind") != "page" or not node.get("id"):
            continue
        route_key = _normalize_route(str(node.get("route") or ""))
        if route_key and route_key not in page_id_by_route:
            page_id_by_route[route_key] = node["id"]
    home_ids = sorted(
        node["id"] for node in nodes
        if node.get("kind") == "page" and _normalize_route(str(node.get("route") or "")) == "/"
    )
    parent_of: dict[str, str] = {}
    try:
        from distr.core.planning import journeys

        hierarchy_matrix = []
        for edge in edges:
            if edge["kind"] not in {"navigation", "journey"}:
                continue
            origin = str(node_by_id.get(edge["from"], {}).get("route") or "")
            destination = str(node_by_id.get(edge["to"], {}).get("route") or "")
            if origin and destination:
                hierarchy_matrix.append({
                    "id": f"{edge['from']}:{edge['to']}:{edge['kind']}",
                    "origin": _normalize_route(origin),
                    "destination": _normalize_route(destination),
                    "kind": "link",
                    "result": "verified",
                })
        hierarchy = journeys.hierarchy_edges({
            "pages": sorted(page_id_by_route),
            "matrix": hierarchy_matrix,
        })
        for row in hierarchy:
            parent_id = page_id_by_route.get(_normalize_route(str(row.get("from") or "")))
            child_id = page_id_by_route.get(_normalize_route(str(row.get("to") or "")))
            if parent_id and child_id and parent_id != child_id:
                parent_of[child_id] = parent_id
                _add_edge(edges, edge_seen, parent_id, child_id, "parent", "navigation hierarchy")
    except Exception:  # noqa: BLE001 - hierarchy derivation is optional
        pass

    # Attach filtered action/POST endpoints as action metadata on their parent page where possible.
    page_route_set = {n["route"] for n in nodes if n.get("kind") == "page" and n.get("route")}
    for ep in endpoints:
        ep_route = str(ep.get("route") or "")
        parent_route = None
        if ep_route:
            # Prefer the closest exact segment prefix (e.g. /passports/:pk/parse -> /passports/:pk)
            parts = [p for p in _normalize_route(ep_route).split("/") if p]
            for length in range(len(parts) - 1, 0, -1):
                candidate = "/" + "/".join(parts[:length])
                if candidate in by_route:
                    parent_route = candidate
                    break
            if not parent_route:
                parent_route = _parent_route(ep_route, page_route_set)
        if parent_route and parent_route in by_route:
            parent_node = node_by_id.get(by_route[parent_route])
            if parent_node is not None:
                ep["parent_node_id"] = parent_node["id"]
                parent_node.setdefault("actions", []).append({
                    "route": ep_route,
                    "view": ep.get("view") or "",
                    "url_name": ep.get("url_name") or "",
                    "methods": ep.get("methods") or ["POST"],
                    "source_file": ep.get("source") or "",
                    "source_line": ep.get("line"),
                })

    # Quarantine unreachable missing/stale orphan nodes out of the primary canvas grid.
    incoming_targets = {e["to"] for e in edges}
    orphans: list[dict[str, Any]] = []
    active_nodes: list[dict[str, Any]] = []
    for node in nodes:
        if node.get("kind") != "page":
            active_nodes.append(node)
            continue
        if not node.get("route"):
            continue
        is_orphan = (
            node.get("reality") == "stale"
            or (
                node.get("status") == "missing"
                and not node.get("view")
                and not node.get("template")
                and node.get("id") not in incoming_targets
            )
        )
        if is_orphan:
            orphans.append({**node, "reality": "stale"})
        else:
            active_nodes.append(node)
    nodes = active_nodes

    # Named sections: Home, each top-level area reached from Home, and Other pages
    # for disconnected pages (never given an invented parent).
    active_by_id = {n["id"]: n for n in nodes if n.get("id")}
    home_id_set = set(home_ids)
    section_by_node: dict[str, str] = {}
    for node in nodes:
        if node.get("kind") != "page":
            continue
        node_id = node.get("id")
        if node_id in home_id_set:
            section_by_node[node_id] = "Home"
            continue
        branch_id = None
        current = node_id
        chain: set[str] = set()
        while current in parent_of and current not in chain:
            chain.add(current)
            parent = parent_of[current]
            if parent in home_id_set:
                branch_id = current
                break
            current = parent
        if branch_id and branch_id in active_by_id:
            node["section"] = str(active_by_id[branch_id].get("label") or "Section")
        else:
            node["section"] = "Other pages"
        section_by_node[node_id] = node["section"]
    sections_map: dict[str, list[str]] = {}
    for node in nodes:
        if node.get("kind") == "page" and node.get("id") in section_by_node:
            label = section_by_node[node["id"]]
            node["section"] = label
            sections_map.setdefault(label, []).append(node["id"])
    sections = [
        {
            "id": re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-") or "section",
            "label": label,
            "page_ids": ids,
        }
        for label, ids in sorted(
            sections_map.items(),
            key=lambda item: (0 if item[0] == "Home" else 2 if item[0] == "Other pages" else 1, item[0]),
        )
    ]

    coverage, note = _coverage(nodes, len(templates))
    if omitted_node_count:
        coverage = 'incomplete'
        note = (note + f' {omitted_node_count} source-backed nodes were omitted by the {_MAX_SITEMAP_NODES}-node limit.').strip()
    if _python_routes['limitations']:
        serious = [row for row in _python_routes['limitations'] if _limitation_affects_pages(row)]
        if serious:
            note = (note + ' Some URL or view modules could not be fully parsed.').strip()
        # Backup files, management commands and dynamic loops elsewhere are
        # recorded as limitations, but they do not make the page map itself partial.
    return {
        "version": _SITEMAP_VERSION,
        "source": "html-views-urls",
        "coverage": coverage,
        "note": note,
        "nodes": nodes,
        "edges": edges,
        "orphans": orphans,
        "sections": sections,
        "scaffolding": scaffolding,
        # Routes that answer with data rather than markup. Reported so the UI can
        # say "62 pages, 19 endpoints" instead of drawing blank page boxes.
        "endpoints": endpoints,
        # Which stack actually holds the pages. Tensology's Django side is an API;
        # its pages are React. Reported so a thin plan can explain itself instead
        # of rendering 81 blank boxes.
        "stacks": _stack_summary(root),
        'python_route_stats': _python_routes['stats'],
        'limitations': _python_routes['limitations'],
        'omitted_node_count': omitted_node_count,
    }

def stage_page_inventory(project_root, project_id, boards, *, host="", observations=()):
    """Explicit review projection only. Reading a board never schedules a scan."""
    from .project_scan import scan_inventory_sources
    from .page_inventory import reconcile
    return reconcile(project_id, host, scan_inventory_sources(Path(project_root)), boards, observations)
