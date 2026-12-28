"""Read-only observations. No imports, subprocesses or execution from scanned trees."""
import ast
from collections import defaultdict
from functools import lru_cache
import hashlib
import re
from pathlib import Path

from tree_sitter import Language, Parser, Query, QueryCursor
import tree_sitter_javascript as js
import tree_sitter_typescript as ts

from . import project_scan as scan
from .python_routes import inventory_fastapi_routes

LANGS = {".tsx": Language(ts.language_tsx()), ".ts": Language(ts.language_typescript()),
         ".js": Language(js.language())}
EXCLUDE = {"tests", "test", "fixtures", "e2e", "backup", "backups", "references",
           "vendor", "docs", "artifacts", "output", "tmp", "logs", "secrets", "coverage",
           "media", "test-results", "staticfiles", "venv", "sandbox", "migrations"}
JS = {".js", ".jsx", ".tsx", ".ts", ".mjs"}
ENTRY = {"app", "main", "routes", "router", "routesconfig", "urls", "index", "routemanifest"}


def text(node):
    return node.text.decode("utf8", "replace") if node else ""


def literal(node):
    if node and node.type == "jsx_expression":
        node = node.named_child(0) if node.named_child_count else None
    if node and node.type in ("string", "template_string") and not any(
            x.type == "template_substitution" for x in node.named_children):
        return text(node)[1:-1]
    return ""


def fields(node):
    if node.type == "object":
        return {text(x.child_by_field_name("key")).strip("'\""): x.child_by_field_name("value")
                for x in node.named_children if x.type == "pair"}
    return {text(x.named_child(0)): (x.named_child(1) if x.named_child_count > 1 else None)
            for x in node.named_children if x.type == "jsx_attribute"}


def ancestors(node):
    node = node.parent
    while node:
        yield node
        node = node.parent


@lru_cache(maxsize=3)
def route_query(lang):
    query = "(object) (switch_case) (if_statement) (call_expression)"
    if lang != LANGS[".ts"]:
        query += " (jsx_self_closing_element) (jsx_opening_element)"
    return Query(lang, "[" + query + "] @item")


def frontend(path, data, source, rows, issues):
    lang = LANGS.get(path.suffix, LANGS[".js"])
    tree = Parser(lang).parse(data)
    entry = path.stem.lower() in ENTRY or "router" in path.stem.lower()
    if entry and tree.root_node.has_error:
        issues.append(f"{source}: incomplete syntax")
    nodes = QueryCursor(route_query(lang)).captures(tree.root_node)
    for n in sorted(nodes.get("item", []), key=lambda x: x.start_byte):
        line = n.start_point.row + 1

        def emit(route, origin="frontend", **extra):
            if route and not route.startswith(("#", "mailto:", "tel:", "javascript:")):
                rows.append(dict(source=source, line=line, route=route, origin=origin, **extra))

        if n.type in ("switch_case", "if_statement"):
            if not entry:
                continue
            value = literal(n.child_by_field_name("value"))
            if n.type == "if_statement":
                cond = text(n.child_by_field_name("condition"))
                for route in re.findall(r"""(?:path\w*|page|route)\s*===?\s*['"](/[^'"]*)""", cond, re.I):
                    component = re.search(r"return\s*\(?\s*<([\w.]+)", text(n.child_by_field_name("consequence")))
                    if component:
                        emit(route, handler=component[1], access="unknown")
                    else:
                        emit(route, "comparison")
                if ".match(" in cond or ".startsWith(" in cond:
                    issues.append(f"{source}:{line} conditional route")
            elif value.startswith("/"):
                branch = n
                while branch and "return" not in text(branch) and branch.type == "switch_case":
                    branch = branch.next_named_sibling
                match = re.search(r"return\s*\(?\s*<([\w.]+)", text(branch))
                emit(value, handler=match[1] if match else "", access="unknown")
            continue
        if n.type == "call_expression":
            fn = text(n.child_by_field_name("function"))
            args = n.child_by_field_name("arguments")
            first = literal(args.named_child(0)) if args and args.named_child_count else ""
            if entry and fn.endswith(".match") and args and args.named_child_count and args.named_child(0).type == "regex":
                raw = text(args.named_child(0)).strip("/")
                if raw.startswith("^\\/") and raw.endswith("$"):
                    route = raw[1:-1].replace("\\/", "/").replace(r"\d+", ":id").replace("([^/]+)", ":slug")
                    if not re.search(r"[()|\\+?]", route):
                        emit(route, handler=fn, access="unknown")
            if re.fullmatch(r"(?:router|app)\.(get|post|put|patch|delete)", fn):
                if first:
                    emit(first, "server", method=fn.split(".")[1].upper(),
                         kind="screen" if ".render(" in text(n) else "api")
                else:
                    issues.append(f"{source}:{line} dynamic server path")
            elif fn in {"navigate", "redirect", "history.push", "router.push"} and first.startswith("/"):
                emit(first, "link")
            continue
        props = fields(n)
        jsx = n.type != "object"
        tag = text(n.child_by_field_name("name")) if jsx else ""
        key = "url" if "url" in props else "path"
        declared = tag == "Route" or (not jsx and key in props and
                    (entry or props.keys() & {"view", "component", "element", "redirect", "children"}))
        if not declared:
            if not jsx and "path" in props and ("seoTitle" in props or "slug" in props):
                registry = next((x for x in ancestors(n) if x.type == "variable_declarator"), None)
                dest = literal(props["path"])
                if registry and dest.startswith("/"):
                    emit(dest, "registry", handler=text(registry.child_by_field_name("name")), access="unknown")
                    continue
            for attr in ("href", "to", "path", "url"):
                dest = literal(props.get(attr))
                if dest.startswith("/") and not dest.startswith("//"):
                    emit(dest, "link")
            continue
        if key not in props and "index" not in props:
            continue
        route = literal(props.get(key))
        if not route and "index" not in props and text(props.get(key)) not in ("''", '""'):
            issues.append(f"{source}:{line} dynamic route expression")
            continue
        chain = [props]
        for parent in ancestors(n):
            if parent.type == "jsx_element" and text(parent.named_child(0).child_by_field_name("name")) == "Route":
                chain.append(fields(parent.named_child(0)))
            elif parent.type == "object" and not jsx:
                chain.append(fields(parent))
        guard = "public"
        for item in chain:
            if item is not props and not route.startswith("/"):
                prefix = literal(item.get("path") or item.get("url"))
                if prefix:
                    route = prefix.rstrip("/") + "/" + route
            for field in ("auth", "requiresAuth", "protected", "staff", "admin"):
                if field in item:
                    flag = text(item[field]).strip("{}")
                    if flag in ("true", ""):
                        if field in ("admin", "staff"):
                            guard = "staff"
                        elif guard != "staff":
                            guard = "customer"
                    elif flag != "false" and guard == "public":
                        guard = "unknown"
                        issues.append(f"{source}:{line} dynamic {field}")
            if "ProtectedRoute" in text(item.get("element")) and guard == "public":
                guard = "customer"
        handler = next((text(props[k]).strip("'\"{}") for k in ("view", "component", "name") if k in props), "")
        element = text(props.get("element"))
        component = re.search(r"<([\w.]+)", element)
        target = literal(props.get("redirect") or props.get("redirectTo"))
        redirect = re.search(r"""<Navigate\b[^>]*\bto=['"]([^'"]+)""", element)
        emit(route or "/", handler=component[1] if component else handler[:120],
             access=guard, nested=literal(props.get("nested")), entry=source,
             redirect=redirect[1] if redirect else target, base=text(props.get("base")) == "true")
    if entry:
        for row in scan.scan_dispatch_routes(data.decode("utf8", "replace")):
            rows.append(dict(source=source, route=row["url"], handler=row["component"],
                             origin="dispatch", access="unknown"))


def view_index(root, files):
    views = defaultdict(list)
    for file in files:
        if not (file.stem.endswith("views") or file.parent.name == "views" or file.stem.startswith("views_")):
            continue
        if file.suffix != ".py":
            continue
        try:
            tree = ast.parse(file.read_bytes())
        except (SyntaxError, ValueError):
            continue
        for node in tree.body:
            if not isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            parents = [ast.unparse(x) for x in getattr(node, "bases", []) + node.decorator_list]
            body = ast.unparse(node)
            calls = {scan._ast_name(x.func) for x in ast.walk(node) if isinstance(x, ast.Call)}
            template = scan._RENDER_TEMPLATE.search(body) or scan._TEMPLATE_ATTR.search(body)
            markup = bool(template or calls.intersection({"render", "render_to_response", "_render_seo_shell"}))
            endpoint = not markup and (any("APIView" in x or "ViewSet" in x for x in parents)
                                       or bool(calls.intersection({"JsonResponse", "Response", "api_response"})))
            views[node.name].append(dict(source=file.relative_to(root).as_posix(), line=node.lineno,
                template=template[1] if template else "", endpoint=endpoint, markup=markup,
                redirects=not markup and ("RedirectView" in parents or
                    bool(calls.intersection({"redirect", "HttpResponseRedirect", "HttpResponsePermanentRedirect"}))
                    and not endpoint),
                auth=any(scan._AUTH_DECORATOR.search("@" + x) or scan._AUTH_MIXIN.search(x) for x in parents),
                admin_auth=any(scan._ADMIN_AUTH_HINT.search(x) for x in parents),
                post_only=any("require_POST" in x for x in parents) or
                (isinstance(node, ast.ClassDef) and "def post(" in body and "def get(" not in body)))
    return views


def django(root, files, rows, issues):
    views = view_index(root, files)
    templates = scan._template_index(files, root)
    paths = [p for p in files if p.name == "urls.py"]
    declarations, mounted = {}, set()
    for path in paths:
        source = path.relative_to(root).as_posix()
        declarations[path] = []
        try:
            tree = ast.parse(path.read_bytes())
        except (SyntaxError, ValueError):
            issues.append(f"{source}: invalid URL file")
            continue
        for call in sorted((x for x in ast.walk(tree) if isinstance(x, ast.Call)), key=lambda x: x.lineno):
            if scan._ast_name(call.func) not in {"path", "url", "re_path"} or len(call.args) < 2:
                continue
            route = scan._ast_string(call.args[0])
            target = call.args[1]
            if route is not None and route.startswith("^"):
                route = re.sub(r"\(\?P<(\w+)>[^)]+\)", r":\1", route[1:].rstrip("$"))
            if route is None or re.search(r"[\[\]()^$|*+?]", route):
                issues.append(f"{source}:{call.lineno} unresolved route or regular expression")
                continue
            if isinstance(target, ast.Call) and scan._ast_name(target.func) == "include":
                module = scan._ast_string(target.args[0]) if target.args else None
                if target.args and ast.unparse(target.args[0]).endswith(".urls"):
                    router = ast.unparse(target.args[0]).removesuffix(".urls")
                    registered = [c for c in ast.walk(tree) if isinstance(c, ast.Call) and
                                  ast.unparse(c.func) == router + ".register" and len(c.args) >= 2]
                    for c in registered:
                        part = scan._ast_string(c.args[0])
                        if part:
                            declarations[path].append((route + part, dict(source=source, line=c.lineno,
                                origin="django", handler=scan._ast_name(c.args[1]), kind="api")))
                    if registered:
                        issues.append(f"{source}:{call.lineno} router base only, generated actions unresolved")
                        continue
                options = [p for p in paths if module and
                           p.with_suffix("").parts[-len(module.split(".")):] == tuple(module.split("."))]
                if len(options) == 1:
                    mounted.add(options[0])
                    declarations[path].append((route, options[0]))
                else:
                    issues.append(f"{source}:{call.lineno} unresolved include {module or 'expression'}")
                continue
            wrapped = target
            while (isinstance(wrapped, ast.Call) and wrapped.args and
                   scan._ast_name(wrapped.func) in {"login_required", "staff_member_required", "is_logged_in",
                                                   "is_staff_logged_in", "require_safe", "admin_view", "csrf_exempt"}):
                wrapped = wrapped.args[0]
            view = scan._django_view_name(wrapped)
            handler = ast.unparse(wrapped).split("(")[0]
            candidates = views.get(view, [])
            local = [m for m in candidates if (root / m["source"]).is_relative_to(path.parent)]
            candidates = local or candidates
            if "." in handler:
                qualified = [m for m in candidates if Path(m["source"]).stem == handler.split(".")[0]]
                candidates = qualified or candidates
            meta = candidates[-1] if len({m["source"] for m in candidates}) == 1 else {}
            if len(candidates) > 1:
                issues.append(f"{source}:{call.lineno} ambiguous view {view}")
            template = meta.get("template", "")
            target_text = ast.unparse(target)
            access = "unknown"
            if handler == "admin.site.urls" or "is_staff_logged_in" in target_text or meta.get("admin_auth") or "staff_member_required" in target_text:
                access = "staff"
            elif meta.get("auth") or "login_required" in target_text or "is_logged_in" in target_text:
                access = "customer"
            redirect = ""
            if isinstance(target, ast.Call) and view == "RedirectView":
                redirect = next((scan._ast_string(k.value) for k in target.keywords if k.arg == "url"), "")
            if not view and not handler.endswith(".urls"):
                issues.append(f"{source}:{call.lineno} unresolved view")
            row = dict(source=source, line=call.lineno, origin="django", handler=handler,
                       view=view, access=access, view_file=meta.get("source"), view_line=meta.get("line"),
                       template=scan._resolve_template_key(template, templates) if template else "",
                       kind=("redirect" if meta.get("redirects") or view.endswith("RedirectView")
                             else "unknown" if not view and not handler.endswith(".urls") else "screen"),
                       redirect=redirect, method="POST" if meta.get("post_only") else "GET",
                       endpoint=not meta.get("markup") and scan._looks_like_endpoint(view, route, view_meta=meta))
            declarations[path].append((route, row))

    def visit(path, prefix, stack):
        if path in stack:
            issues.append(f"{path.relative_to(root)}: recursive include")
            return
        for part, item in declarations[path]:
            full = prefix + part
            if isinstance(item, Path):
                visit(item, full, stack | {path})
            else:
                rows.append(dict(item, route="/" + full.lstrip("/")))

    roots = set()
    for file in files:
        if file.suffix == ".py" and (file.name == "settings.py" or file.parent.name == "settings"):
            for name in re.findall(r"""(?m)^ROOT_URLCONF\s*=\s*["']([\w.]+)""", scan._read_limited(file)):
                options = [p for p in paths if p.with_suffix("").parts[-len(name.split(".")):] == tuple(name.split("."))]
                if options:
                    roots.update(p for p in options if len(p.parts) == min(len(x.parts) for x in options))
    for path in paths:
        if path in roots or (not roots and path not in mounted):
            visit(path, "", set())
        elif path not in mounted:
            for part, row in declarations[path]:
                if isinstance(row, dict):
                    issues.append(f"{row['source']}:{row['line']} unmounted {part}")


def discover(root):
    rows, issues, files, python = [], [], [], []
    digest = hashlib.sha256()
    entries, components, documents = [], {}, []
    for path in scan._source_files_python(root):
        rel = path.relative_to(root)
        if EXCLUDE.intersection(x.lower() for x in rel.parts[:-1]):
            continue
        if path.suffix not in JS | {".py", ".html", ".vue", ".svelte"} or path.name.endswith((".min.js", ".d.ts")):
            continue
        if path.stat().st_size > 2_000_000:
            issues.append(f"{rel}: over 2MB")
            continue
        data = path.read_bytes()
        source = rel.as_posix()
        digest.update(source.encode() + b"\0" + hashlib.sha256(data).digest())
        files.append(path)
        if path.suffix == ".py":
            python.append(path)
        elif path.suffix in JS:
            if "pages" in rel.parts:
                parts = rel.with_suffix("").parts[rel.parts.index("pages")+1:]
                name = "_".join(parts).lower()
                overlays = sorted(set(re.findall(r"<([A-Z]\w*(?:Modal|Dialog|Drawer|Popover))\b", data.decode("utf8","replace"))))
                components.setdefault(name, []).append((source, overlays))
            if path.stem.lower() in ENTRY:
                entries.append(source)
            if any(word in data for word in (b"path", b"Path", b"url", b"href", b"Route", b"to=", b"router.", b"app.", b"navigate(")):
                frontend(path, data, source, rows, issues)
        else:
            if path.name == "index.html" and "templates" not in rel.parts and b"<script" in data:
                documents.append(source)
            for i, line in enumerate(data.decode("utf8", "replace").splitlines(), 1):
                for link in re.findall(r"""href\s*=\s*["'](/(?!/)[^'"{} ]*)["']""", line):
                    rows.append(dict(source=source, line=i, route=link, origin="link"))
    for row in rows:
        if row["origin"] != "frontend":
            continue
        files_for_view = components.get(row.get("handler", "").lower(), [])
        if len(files_for_view) == 1:
            row["component_file"], row["overlays"] = files_for_view[0]
    django(root, files, rows, issues)
    if any(b"fastapi" in p.read_bytes() for p in python):
        result = inventory_fastapi_routes(root, python, max_routes=10000, max_pages=5000)
        issues.extend(str(x) for x in result["limitations"])
        for row in result["routes"]:
            if row["registration"] != "registered" or not row.get("route"):
                issues.append(f"{row['source']}:{row['line']} unresolved Python registration")
                continue
            for method in row["methods"]:
                rows.append(dict(origin="fastapi", method=method, source=row["source"], line=row["line"],
                                 handler=row["handler"], route=row["route"],
                                 kind="screen" if row["kind"] == "html" else row["kind"], template=row.get("template")))
    if not any(r["route"] == "/" and r["origin"] in ("frontend", "django", "fastapi") for r in rows):
        if len(documents) == 1:
            rows.append(dict(origin="frontend", route="/", handler=documents[0], source=documents[0],
                             access="unknown", line=1))
            issues.append(f"{documents[0]}: check deployment mount")
        else:
            issues.extend(f"{doc}: unknown deployment mount" for doc in documents)
    return dict(observations=rows, issues=sorted(set(issues)), entries=entries,
                fingerprint=digest.hexdigest(), files=len(files), exclusions=sorted(EXCLUDE | scan._SKIP_DIR))

