"""Deterministic project → plan builders for any linked project folder.

Same pipeline for every board. Stdlib only. No project-specific shortcuts.

Flow: inventory → render → assess → deepen → repeat until adequate or
max passes. One-shot dumps are not enough; each pass must close real gaps
in wireframes, ERD, and requirements.
"""

from __future__ import annotations

import ast
import logging
import hashlib
from html import unescape
import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

_ROUTE_BLOCK = re.compile(r"\{[^{}]+\}", re.DOTALL)
_USESTATE_OBJ = re.compile(r"useState\(\s*\{([^}]+)\}", re.DOTALL)
_LABEL = re.compile(
    r"""(?:label|placeholder|aria-label)=\{?["']([^"']{2,40})["']\}?"""
    r"""|>([A-Z][^<>{]{1,40})</(?:label|Label|Button|button)>""",
    re.IGNORECASE,
)
_BUTTON_TEXT = re.compile(
    r"""<(?:button|Button)[^>]*>\s*([^<{]{2,40})\s*</(?:button|Button)>"""
    r"""|["'](?:submit|label|children)["']\s*:\s*["']([^"']{2,40})["']""",
    re.IGNORECASE,
)
logger = logging.getLogger(__name__)

_SKIP_DIR = {
    ".git",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".next",
    "dist",
    "build",
    "vendors",
    "migrations",
    "planning",
    ".planning",
    "media",
    "staticfiles",
    "tmp",
    "venv",
    ".venv",
    "site-packages",
    "seed-corpus-pack",
    "reference",
    "vendor",
    "tests",
    "test",
    "fixtures",
    "examples",
}
_SKIP_APPS = {"woocommerce", "translatable"}
# Trees that ship inside a project but are not its own code: release build output,
# and third-party packs vendored with a .decisions-vendor.json marker.
_BUILD_OUTPUT_PATHS = {("installer", "release")}
_VENDOR_MARKER = ".decisions-vendor.json"


def _bundled_tree(root: Path, directory: Path) -> bool:
    """True for a build-output or vendored directory below the selected root."""
    try:
        parts = directory.relative_to(root).parts
    except ValueError:
        return False
    if any(parts[:len(prefix)] == prefix for prefix in _BUILD_OUTPUT_PATHS):
        return True
    return bool(parts) and (directory / _VENDOR_MARKER).is_file()


def _inside_bundled_tree(root: Path, path: Path) -> bool:
    parts = path.relative_to(root).parts
    return any(_bundled_tree(root, root.joinpath(*parts[:index])) for index in range(1, len(parts)))
_MODEL_BASES = {"Model", "MPTTModel", "TranslatableModel"}
_REL_KINDS = {"ForeignKey", "OneToOneField", "ManyToManyField"}
_MERMAID_TYPE = {
    "CharField": "string",
    "TextField": "string",
    "SlugField": "string",
    "EmailField": "string",
    "URLField": "string",
    "UUIDField": "string",
    "JSONField": "string",
    "FileField": "string",
    "ImageField": "string",
    "IntegerField": "int",
    "PositiveIntegerField": "int",
    "SmallIntegerField": "int",
    "BigIntegerField": "int",
    "BooleanField": "bool",
    "NullBooleanField": "bool",
    "DecimalField": "float",
    "FloatField": "float",
    "DateField": "date",
    "DateTimeField": "date",
    "TimeField": "date",
}
_PRIMARY_GROUPS = {"Core", "Account", "Commerce", "Auction", "Sport", "Logistics", "Ops", "Pages"}
_GROUP_RANK = {
    "Auction": 0,
    "Commerce": 1,
    "Logistics": 2,
    "Sport": 3,
    "Account": 4,
    "Ops": 5,
    "Core": 6,
    "Pages": 7,
    "Support": 8,
    "Blog": 9,
}
_AUTH_FIELD_TOKENS = {"email", "password", "username", "firstname", "lastname", "rememberme", "confirmpassword"}
_AUTH_ENTITY_HINTS = {"user", "profile", "account", "customer", "buyer", "seller", "member"}
_MAX_DEEP_SCREENS = 36
_MAX_ERD_CHARS = 95_000
_MAX_WIRE_CHARS = 190_000
_SUBMIT_LITERAL = re.compile(
    r"""type=["']submit["'][\s\S]{0,240}?['\"]([A-Za-z][^'\"]{1,40})['\"]""",
    re.IGNORECASE,
)


_DISMISS_LABELS = {"x", "×", "✕", "✖", "close", "dismiss"}
_FIELD_OPEN = re.compile(
    r"<(LabelText|TextField|OutlinedInput|textarea|select|input)\b([^>]*)>",
    re.IGNORECASE | re.DOTALL,
)
_ATTR_VALUE = re.compile(
    r"""\b(label|name|placeholder|type|aria-label)\s*=\s*(?:\{)?["']([^"']{1,80})["']""",
    re.IGNORECASE,
)
_HEADING_TEXT = re.compile(r"<h[1-6]\b[^>]*>\s*([^<{][^<]{1,80})", re.IGNORECASE)
_REGION_BLOCK = re.compile(
    r"<(header|footer|nav|main|aside|section)\b[^>]*>([\s\S]{0,500}?)</\1>",
    re.IGNORECASE,
)
_HERO_MARK = re.compile(
    r"""className\s*=\s*["'][^"']*\bhero\b[^"']*["'][^>]*>\s*([^<]{1,80})""",
    re.IGNORECASE,
)
_ACTION_TEXT = re.compile(
    r"<(button|Button|LongButton|SubmitButton)\b(?P<attrs>[^>]*)>(?P<body>[\s\S]{0,160}?)</\1>",
    re.IGNORECASE,
)
_LOCAL_LINK = re.compile(
    r"""<(?:a|DefaultLink|Link)\b([^>]*)>([^<{][^<]{0,60})</(?:a|DefaultLink|Link)>""",
    re.IGNORECASE,
)
_TABLE_MARK = re.compile(r"<table\b[^>]*>([\s\S]{0,4000}?)</table>", re.IGNORECASE)
_TABLE_HEAD = re.compile(r"<th\b[^>]*>\s*([^<{][^<]{0,60})", re.IGNORECASE)
_NAVIGATE_BINDING = re.compile(r"\b(?:const|let)\s+([A-Za-z_$][\w$]*)\s*=\s*useNavigate\s*\(\s*\)")
_NAMED_CLICK = re.compile(r"\bonClick\s*=\s*\{\s*([A-Za-z_$][\w$]*)\s*\}")
_SIMPLE_HANDLER = re.compile(
    r"(?m)^[ \t]*(?:const|let)[ \t]+([A-Za-z_$][\w$]*)[ \t]*=[ \t]*\([^()\n]*\)[ \t]*=>[ \t]*"
    r"(?:\{(?P<block>[^{}]{0,800})\}|(?P<expression>[^;\n]{1,240}))"
)
_IMPORT_DEFAULT = re.compile(r"""import\s+([A-Za-z_]\w*)\s+from\s+['"](\.[^'"]+)['"]""")
_JSX_TAG = re.compile(r"<([A-Z][A-Za-z0-9]*)\b")
_SKIP_COMPONENT = re.compile(
    r"^(?:Snackbar|Alert|Dialog|Modal|Loading\w*|Error\w*|Icon\w*|Box|Grid|Typography)$"
)


_SKIP_DIR_LIST = sorted(_SKIP_DIR)
_BUILD_OUTPUT_PREFIX_LIST = [list(p) for p in sorted(_BUILD_OUTPUT_PATHS)]


def _native_walk_source_files(
    root: Path,
    *,
    names: tuple[str, ...] | None = None,
    suffixes: tuple[str, ...] | None = None,
    limit: int = 0,
) -> list[Path] | None:
    """Use GIL-free Rust walker in decisions_native when compiled; return None to fall back."""
    try:
        import decisions_native

        walker = getattr(decisions_native, "walk_source_files", None)
        if walker is None:
            return None
        raw = walker(
            str(root),
            _SKIP_DIR_LIST,
            _BUILD_OUTPUT_PREFIX_LIST,
            _VENDOR_MARKER,
            list(names) if names is not None else None,
            list(suffixes) if suffixes is not None else None,
            int(limit),
        )
        return [Path(p) for p in raw]
    except Exception:
        return None


def _source_files_python(root: Path):
    """Pure-Python fallback walker."""
    for directory, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = sorted(name for name in dirs if name not in _SKIP_DIR
                         and not name.startswith('.') and not name.endswith('.app')
                         and not _bundled_tree(root, Path(directory) / name))
        for name in sorted(files):
            path = Path(directory) / name
            if not name.startswith('.') and not path.is_symlink():
                yield path


def _source_files(root: Path):
    """First-party files relative to the selected root; prune packaged corpora.

    A project deliberately opened inside examples or a seed pack is still a
    project. Only its child trees are excluded, never its ancestor path.
    """
    native = _native_walk_source_files(root)
    if native is not None:
        yield from native
        return
    yield from _source_files_python(root)


def _iter_files(root: Path, names: tuple[str, ...], *, limit: int = 40) -> list[Path]:
    native = _native_walk_source_files(root, names=names, limit=limit)
    if native is not None:
        return native
    found: list[Path] = []
    for path in _source_files_python(root):
        if path.name not in names:
            continue
        found.append(path)
        if len(found) >= limit:
            break
    return found


def _iter_suffix(root: Path, suffixes: tuple[str, ...], *, limit: int = 200) -> list[Path]:
    native = _native_walk_source_files(root, suffixes=suffixes, limit=limit)
    if native is not None:
        return native
    found: list[Path] = []
    for path in _source_files_python(root):
        if path.suffix.lower() not in suffixes:
            continue
        found.append(path)
        if len(found) >= limit:
            break
    return found


def _title(name: str) -> str:
    clean = re.sub(r"[_\-]+", " ", str(name or "").strip())
    return clean[:1].upper() + clean[1:] if clean else "Screen"


def _quote(value: str) -> str:
    return str(value or "").replace('"', "'")


_TEMPLATE_EXPR = re.compile(r"\{\{\s*([^{}]*?)\s*\}\}|\{%[^%]*%\}")
_WIRE_LOCAL_ROUTE = re.compile(r"^(?:#[^\s\\]*|/(?!/)[^\s\\]*)$")


def _wire_route(url: str) -> str | None:
    """A ``route=`` value the wireframe DSL accepts (local anchor or absolute local path), or None.

    Template hrefs such as Django's ``/files/{{ language.iso_code }}/0`` become ``{language.iso_code}``
    placeholders instead of failing the whole project scan; anything still unsafe is left unrouted.
    """
    value = _TEMPLATE_EXPR.sub(
        lambda m: "{" + re.sub(r"\s+", "", m.group(1)) + "}" if m.group(1) is not None else "",
        str(url or "").strip(),
    )
    if not _WIRE_LOCAL_ROUTE.match(value) or any(ord(c) < 32 or ord(c) == 127 for c in value):
        return None
    return value


# Default page skip rules (planning fixes, 12 Nov 2026). A page is skipped only when it is a template
# placeholder or a vendored admin leftover, never because it is unusual:
#   - template expressions or printf/format placeholders: {{ }}, {% %}, %s, {url}, {qs}
#   - the vendored translations-admin language page ({language.iso_code} once {{ }} is unwrapped);
#     the rest of the translations app is first-party and stays
#   - an unresolved Django admin URL name with no route (admin:index, admin:...)
# Example/seed folders are already pruned by _SKIP_DIR / _source_files.
_JUNK_PAGE_TOKEN = re.compile(r"\{\{|\{%|%s|\{url\}|\{qs\}|\{language\.iso_code\}", re.IGNORECASE)


def _is_junk_page(route: str = "", label: str = "") -> bool:
    route, label = str(route or "").strip(), str(label or "").strip()
    if _JUNK_PAGE_TOKEN.search(route) or _JUNK_PAGE_TOKEN.search(label):
        return True
    return not route and bool(re.match(r"admin:", label, re.IGNORECASE))


def _group_for_route(url: str, name: str) -> str:
    path = (url or "").split("?")[0]
    token = f"{path} {name}".lower()
    if path in {"/", ""}:
        return "Core"
    if any(key in token for key in ("login", "logout", "register", "account", "auth", "profile", "password", "activate")):
        return "Account"
    if any(key in token for key in ("auction", "bid", "lot", "hammer", "reserve")):
        return "Auction"
    if any(key in token for key in ("fixture", "match", "league", "sport", "team", "player", "score", "tournament")):
        return "Sport"
    if any(key in token for key in ("track", "shipment", "consign", "delivery", "courier", "parcel", "logistics", "fleet")):
        return "Logistics"
    if any(key in token for key in ("shop", "catalogue", "catalog", "basket", "cart", "checkout", "order", "return", "quote", "voucher", "product")):
        return "Commerce"
    if "blog" in token:
        return "Blog"
    if any(key in token for key in ("support", "faq", "contact", "privacy", "search", "help")):
        return "Support"
    if any(key in token for key in ("admin", "staff", "ops", "dashboard")):
        return "Ops"
    return "Pages"


def _parse_route_block(block: str) -> dict[str, str] | None:
    url_m = re.search(r"""url:\s*['\"]([^'\"]+)['\"]""", block)
    name_m = re.search(r"""name:\s*['\"]([^'\"]+)['\"]""", block)
    if not url_m or not name_m:
        return None
    view_m = re.search(r"""view:\s*['\"]([^'\"]+)['\"]""", block)
    return {
        "url": url_m.group(1),
        "name": name_m.group(1),
        "view": view_m.group(1) if view_m else "",
    }


def _read_text_prefix(path: Path, limit: int) -> str:
    """Read at most ``limit`` characters instead of loading the whole file.

    ``path.read_text()[:limit]`` still allocates the entire file first, so a
    huge bundle or log in a scanned project would blow up memory for a prefix
    we immediately throw away. Returns "" if the file cannot be read.
    """
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as stream:
            return stream.read(limit)
    except OSError:
        return ""


def scan_frontend_routes(project_root: Path) -> list[dict[str, str]]:
    """Parse common React/JS route tables into ordered route rows."""
    rows: list[dict[str, str]] = []
    seen: set[str] = set()
    for path in _iter_files(project_root, ("routes.jsx", "routes.js", "Routes.jsx", "Routes.js")):
        text = path.read_text(encoding="utf-8", errors="replace")
        for block in _ROUTE_BLOCK.findall(text):
            parsed = _parse_route_block(block)
            if not parsed:
                continue
            url, name = parsed["url"], parsed["name"]
            if url in {"*", ""} or url in seen:
                continue
            if url.startswith("/api") or url.startswith("^"):
                continue
            seen.add(url)
            rows.append(
                {
                    "url": url,
                    "name": name,
                    "view": parsed.get("view") or "",
                    "title": _title(name),
                    "group": _group_for_route(url, name),
                    "source": str(path.relative_to(project_root)),
                }
            )
            if len(rows) >= 80:
                return rows
    if rows:
        return rows
    for entry in _parse_url_maps(list(_iter_files(project_root, ("urls.py",), limit=40)), project_root):
        route = entry["route"]
        if route in seen:
            continue
        seen.add(route)
        name = entry["url_name"]
        rows.append({"url": route, "name": name, "view": entry["view"], "title": _title(name),
                     "group": _group_for_route(route, name), "source": entry["source"]})
        if len(rows) >= 80:
            break
            if len(rows) >= 60:
                break
        if len(rows) >= 60:
            break
    return rows


def _python_leaf(node: ast.AST | None) -> str:
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.rsplit(".", 1)[-1]
    return ""


def _django_declarations(node: ast.ClassDef) -> dict[str, ast.AST | None]:
    declarations = {}
    for member in node.body:
        if isinstance(member, (ast.Assign, ast.AnnAssign)):
            targets = member.targets if isinstance(member, ast.Assign) else [member.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    declarations[target.id] = member.value
    return declarations


_DISPATCH_VAR = r"(?:page|path|pathname|currentPath|route|location\.pathname)"
_DISPATCH_EQ = re.compile(_DISPATCH_VAR + r"""\s*===?\s*['"](/[^'"]*)['"]""")
_DISPATCH_PREFIX = re.compile(_DISPATCH_VAR + r"""\.startsWith\(\s*['"](/[^'"]*)['"]""")
_DISPATCH_MATCH = re.compile(r"(?:const|let)\s+([A-Za-z_$][\w$]*)\s*=\s*" + _DISPATCH_VAR + r"\.match\(\s*/(\^\\/(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\n\[])*)/[a-z]*\s*\)")
_DISPATCH_TAG = re.compile(r"<([A-Z][\w$]*)\b")
_IMPORT_NAMES = re.compile(r"""import\s+(?:([A-Za-z_$][\w$]*)\s*,?\s*)?(?:\{([^}]*)\})?\s*from\s+['"](\.[^'"]+)['"]""")
_LAZY_IMPORT = re.compile(r"""(?:const|let)\s+([A-Z][\w$]*)\s*=\s*(?:React\.)?lazy\(\s*\(\)\s*=>\s*import\(\s*['"](\.[^'"]+)['"]""")
_DISPATCH_ENTRY_NAMES = ("App.tsx", "App.jsx", "App.js", "main.tsx", "main.jsx", "main.js", "routes.tsx", "routes.jsx", "router.tsx", "router.jsx")
_WRAPPER_TAGS = {"Suspense", "Fragment", "StrictMode", "ErrorBoundary"}
MIN_DISPATCH_ROUTES = 3


def _regex_routes(pattern: str) -> list[tuple[str, list[str]]]:
    """``^\\/charters\\/(\\d+)\\/edit$`` -> [("/charters/:id/edit", [])]; alternation groups expand.

    Returns (route, captured alternatives) pairs so a dispatch line that tests one value
    (``kind === "charters"``) can pick its own route.
    """
    body = pattern.strip()
    body = body[1:] if body.startswith("^") else body
    body = body[:-1] if body.endswith("$") else body
    body = re.sub(r"\\/\?$", "", body).replace("\\/", "/")
    options: list[tuple[str, list[str]]] = [("", [])]
    position = 0
    while position < len(body):
        char = body[position]
        if char == "(":
            depth, end = 0, position
            while end < len(body):
                if body[end] == "(" and (end == 0 or body[end - 1] != "\\"):
                    depth += 1
                elif body[end] == ")" and body[end - 1] != "\\":
                    depth -= 1
                    if depth == 0:
                        break
                end += 1
            group = body[position + 1:end]
            capturing = not group.startswith("?:")
            group = group[2:] if not capturing else group
            position = end + 1
            if position < len(body) and body[position] in "?*+":
                position += 1
            if re.fullmatch(r"[A-Za-z0-9_/-]+(?:\|[A-Za-z0-9_/-]+)*", group):
                alternatives = group.split("|")
                options = [(route + alt, picked + ([alt] if capturing else [])) for route, picked in options for alt in alternatives]
            else:
                token = ":id" if re.search(r"\\d", group) else ":uuid" if "{36}" in group else ":token"
                options = [(route + token, picked) for route, picked in options]
            continue
        if char == "\\" and position + 1 < len(body):
            options = [(route + body[position + 1], picked) for route, picked in options]
            position += 2
            continue
        if char in "?*+":
            position += 1
            continue
        options = [(route + char, picked) for route, picked in options]
        position += 1
    out = []
    for route, picked in options:
        route = "/" + route.strip("/") if route.strip("/") else "/"
        if re.fullmatch(r"/[\w:./-]*", route):
            out.append((route, picked))
    return out


def _dispatched_component(line: str) -> str:
    """The page a ``return <Shell><Page/></Shell>`` line renders: the first tag that does not wrap others."""
    rendered = line.split("return", 1)[1] if "return" in line else ""
    for name in _DISPATCH_TAG.findall(rendered):
        if name in _WRAPPER_TAGS or f"</{name}>" in rendered:
            continue
        return name
    return ""


def scan_dispatch_routes(source: str) -> list[dict[str, str]]:
    """Routes of a hand-rolled router: ``if (page === "/x") return <Page/>`` and ``page.match(/^\\/x\\/(\\d+)$/)``.

    Guard lines (``... && !user``) and lines that render no component are skipped; the first page
    a route renders wins. Returns rows of {url, component}.
    """
    match_vars: dict[str, list[tuple[str, list[str]]]] = {}
    for var, pattern in _DISPATCH_MATCH.findall(source):
        match_vars[var] = _regex_routes(pattern)
    claimed: dict[str, str] = {}
    variant: set[str] = set()      # claimed by a line that also tests something else (a user flag)
    for line in source.splitlines():
        if "return" not in line:
            continue
        condition = line.split("return", 1)[0]
        if not condition.strip().startswith("if") or re.search(r"&&\s*\(?\s*!", condition):
            continue
        component = _dispatched_component(line)
        if not component:
            continue
        routes = _DISPATCH_EQ.findall(condition) + [prefix for prefix in _DISPATCH_PREFIX.findall(condition)]
        for var, options in match_vars.items():
            if not re.search(rf"(?<![\w$.]){re.escape(var)}\b", condition):
                continue
            wanted = re.findall(rf"{re.escape(var)}(?:\[\d+\])?\s*===?\s*['\"]([^'\"]+)['\"]", condition)
            for route, picked in options:
                if wanted and not set(wanted) & set(picked):
                    continue
                routes.append(route)
        route_words = [re.escape(var) for var in match_vars]
        clauses = [c for c in re.split(r"&&|\|\|", condition.split("(", 1)[-1]) if c.strip(" ()")]
        conditional = any(not (re.search(_DISPATCH_VAR, c) or any(re.search(rf"(?<![\w$.]){w}\b", c) for w in route_words))
                          for c in clauses)
        for route in routes:
            route = "/" + route.strip("/") if route.strip("/") else "/"
            if route.startswith("/api"):
                continue
            if route not in claimed or (route in variant and not conditional):
                claimed[route] = component
                if conditional:
                    variant.add(route)
                else:
                    variant.discard(route)
    return [{"url": url, "component": component} for url, component in claimed.items()]


def _component_sources(entry: Path, source: str, root: Path) -> dict[str, Path]:
    """Component name -> the file it is imported from, for an entry file's own imports."""
    out: dict[str, Path] = {}
    pairs: list[tuple[str, str]] = []
    for default, named, spec in _IMPORT_NAMES.findall(source):
        if default:
            pairs.append((default, spec))
        for part in (named or "").split(","):
            name = part.strip().split(" as ")[-1].strip()
            if name:
                pairs.append((name, spec))
    pairs += _LAZY_IMPORT.findall(source)
    for name, spec in pairs:
        target = _component_file(entry, spec, root)
        if target is not None:
            out[name] = target
    return out


def _component_slice(source: str, name: str) -> str:
    """Just one exported component of a file that holds several (``AuthPages.jsx``)."""
    start = re.search(rf"(?m)^(?:export\s+(?:default\s+)?)?(?:function\s+{re.escape(name)}\b|(?:const|let)\s+{re.escape(name)}\s*=)", source)
    if start is None:
        return source
    rest = source[start.end():]
    stop = re.search(r"(?m)^(?:export\s+(?:default\s+)?)?(?:function\s+[A-Z]|(?:const|let)\s+[A-Z][\w$]*\s*=\s*(?:\(|function|React\.|memo|forwardRef))", rest)
    return source[start.start(): start.end() + (stop.start() if stop else len(rest))]


def _dispatch_pages(root: Path, candidates: list[Path], *, cues: bool) -> list[dict[str, Any]]:
    """Pages from the app's hand-rolled router, one row per real route, or [] when there is none."""
    for entry in sorted(candidates + [p for p in root.rglob("main.js") if "node_modules" not in p.parts][:5], key=lambda p: len(p.parts)):
        if entry.name not in _DISPATCH_ENTRY_NAMES:
            continue
        source = _read_text_prefix(entry, 400_000)
        found = scan_dispatch_routes(source)
        if len(found) < MIN_DISPATCH_ROUTES:
            continue
        files = _component_sources(entry, source, root)
        rows: list[dict[str, Any]] = []
        for item in found[:MAX_REACT_PAGES]:
            url, component = item["url"], item["component"]
            path = files.get(component)
            slug = _slugify(url.strip("/").replace("/", "-").replace(":", "")) if url != "/" else "home"
            label = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", component)
            row: dict[str, Any] = {
                "url": url,
                "name": slug,
                "view": component,
                "title": f"{label} · {url}",
                "group": _group_for_route(url, slug),
                "source": (path or entry).relative_to(root).as_posix(),
            }
            if cues:
                text = _component_slice(_read_text_prefix(path, 200_000), component) if path else ""
                cue = _extract_screen_cues(text)
                if path is not None and not _cue_has_content(cue):
                    _merge_imported_cues(cue, path, text, root)
                row["cue"] = cue
            rows.append(row)
        return rows
    return []


_PAGE_DIRS = ("pages", "views", "screens", "routes")
_PATH_COMPARE = re.compile(r"""(?:currentPath|path|pathname|location\.pathname)\s*(?:===|==|startsWith\()\s*['"]([^'"]+)['"]""")
MAX_REACT_PAGES = 120


def scan_react_pages(project_root: Path, *, cues: bool = True) -> list[dict[str, Any]]:
    """Page components in a JS/TS app, with the route each one answers.

    The cue extractor already reads JSX, so a React page needs no new parser -
    it needs the scan to look at the app instead of the API beside it.

    Routes come from the router when it is a table, and from path comparisons
    when it is hand-rolled (`if (currentPath === '/x')`), which is common enough
    to matter. A page with no discoverable route still gets a row, because the
    component is the page.
    """
    root = Path(project_root)
    out: list[dict[str, Any]] = []
    try:
        candidates = [
            p for p in root.rglob("*")
            if p.is_file() and p.suffix.lower() in (".tsx", ".jsx", ".vue", ".svelte")
            and not any(part in _SKIP_DIR or part.startswith(".") or part.endswith(".app")
                        for part in p.relative_to(root).parts)
            and not _inside_bundled_tree(root, p)
        ]
    except Exception:
        return out

    # A hand-rolled router is the sitemap: its routes, not the component files, are the pages.
    dispatched = _dispatch_pages(root, candidates, cues=cues)
    if dispatched:
        return dispatched

    # Routes declared anywhere in the app, so a page can claim one.
    declared: dict[str, str] = {}
    for path in candidates:
        if path.name in ("App.tsx", "App.jsx", "routes.tsx", "routes.jsx", "main.tsx"):
            for found in _PATH_COMPARE.findall(_read_text_prefix(path, 120_000)):
                route = "/" + found.strip("/")
                if route != "/" and route not in declared:
                    declared[route] = route

    pages = [p for p in candidates if any(part in _PAGE_DIRS for part in p.relative_to(root).parts)]
    if not pages:
        # No conventional pages dir: fall back to components under src/.
        pages = [p for p in candidates if "src" in p.relative_to(root).parts]

    for path in sorted(pages)[:MAX_REACT_PAGES]:
        source = _read_text_prefix(path, 80_000)
        title = _title(re.sub(r"[._-]+", " ", path.stem))
        if title.lower() in {"index", "app", "main", "routes"}:
            continue
        slug = _slugify(path.stem)
        route = next((r for r in declared if r.rstrip("/").endswith("/" + slug) or r.rstrip("/") == "/" + slug), "")
        row: dict[str, Any] = {
            "url": route or f"/{slug}",
            "name": slug,
            "view": path.stem,
            "title": title,
            "group": _group_for_route(route or f"/{slug}", slug),
            "source": path.relative_to(root).as_posix(),
        }
        if cues:
            cue = _extract_screen_cues(source)
            # A page is often a composition - Home is Hero + TechStack + FAQ - and
            # holds no markup of its own. Follow its imports before giving up, the
            # same way the JS route path does.
            if not _cue_has_content(cue):
                _merge_imported_cues(cue, path, source, root)
            row["cue"] = cue
        out.append(row)
    return out


MAX_IMPORT_FOLLOW = 6


def _merge_imported_cues(cue: dict[str, Any], page: Path, source: str, root: Path) -> None:
    """Merge the cues of a page's own components, bounded and depth-1."""
    followed = 0
    for name, spec in _IMPORT_DEFAULT.findall(source):
        if followed >= MAX_IMPORT_FOLLOW:
            break
        if _SKIP_COMPONENT.search(name or ""):
            continue
        child = _component_file(page, spec, root)
        if child is None or child == page:
            continue
        child_text = _read_text_prefix(child, 80_000)
        child_cue = _extract_screen_cues(child_text)
        if _cue_has_content(child_cue):
            _merge_cues(cue, child_cue)
            followed += 1


def _slugify(value: str) -> str:
    text = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "-", str(value or ""))
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", text.lower())).strip("-") or "page"


def scan_django_models(project_root: Path, *, with_fields: bool = False) -> list[dict[str, Any]]:
    """Parse Django model classes and relations without importing Django."""
    entities: dict[str, dict[str, Any]] = {}
    candidates = _iter_files(project_root, ("models.py",), limit=80)
    candidates.sort(
        key=lambda path: (
            0 if "apps" in path.parts else 1,
            1 if any(part in _SKIP_APPS for part in path.parts) else 0,
            str(path),
        )
    )
    for path in candidates:
        if any(part in _SKIP_APPS for part in path.parts):
            continue
        app = path.parent.name
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"), filename=str(path))
        except (OSError, SyntaxError):
            continue
        for node in tree.body:
            if not isinstance(node, ast.ClassDef) or not any(_python_leaf(base) in _MODEL_BASES for base in node.bases):
                continue
            name = node.name
            if name.startswith("_") or name.endswith("Manager"):
                continue
            entity = entities.setdefault(
                name,
                {
                    "name": name,
                    "app": app,
                    "fields": [],
                    "relations": [],
                    "source": str(path.relative_to(project_root)),
                },
            )
            seen_fields = {row["name"] for row in entity["fields"]}
            for field, value in _django_declarations(node).items():
                if not (isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute)
                        and isinstance(value.func.value, ast.Name) and value.func.value.id == "models"):
                    continue
                kind = value.func.attr
                options = {keyword.arg: keyword.value for keyword in value.keywords}
                literal = {key: option.value for key, option in options.items()
                           if isinstance(option, ast.Constant) and type(option.value) is bool}
                if kind in _REL_KINDS:
                    target = _python_leaf(value.args[0] if value.args else options.get("to"))
                    if target:
                        relation = {"field": field, "kind": kind, "target": name if target == "self" else target}
                        if "null" in literal:
                            relation["nullable"] = literal["null"]
                        entity["relations"].append(relation)
                    continue
                mermaid = _MERMAID_TYPE.get(kind)
                if with_fields and mermaid and field not in seen_fields and field not in {"objects", "DoesNotExist", "MultipleObjectsReturned"}:
                    definition = {"name": field, "kind": kind, "mermaid": mermaid}
                    for option, key in (("null", "nullable"), ("primary_key", "primary_key"), ("unique", "unique")):
                        if option in literal:
                            definition[key] = literal[option]
                    entity["fields"].append(definition)
        if len(entities) >= 80:
            break
    return list(entities.values())


def _model_inventory(root: Path, files: list[Path]) -> dict[str, Any]:
    """Combine source-backed models without merging coincident class names."""
    from collections import Counter
    from distr.core.planning.python_models import scan_sqlalchemy_models

    sqlalchemy = scan_sqlalchemy_models(root, files, with_fields=True)
    rows = [*scan_django_models(root, with_fields=True), *sqlalchemy['models']]
    counts = Counter(row['name'] for row in rows)
    names, qualified, used = {}, {}, set()
    for row in rows:
        identity = row.get('qualified_name') or f"{row['source']}:{row['name']}"
        name = row['name']
        if counts[name] > 1:
            name = re.sub(r'[^A-Za-z0-9_]', '_', identity)
            if name in used:
                name += '_' + hashlib.sha256(identity.encode()).hexdigest()[:10]
        while name in used:
            name += '_'
        used.add(name)
        names[id(row)] = name
        qualified[identity] = name
    result = []
    for row in rows:
        relations = []
        for relation in row.get('relations') or []:
            target = qualified.get(relation.get('target_qualified_name'))
            if target is None and counts[relation['target']] == 1:
                target = next(names[id(candidate)] for candidate in rows if candidate['name'] == relation['target'])
            if target is not None:
                relations.append({**relation, 'target': target})
        result.append({**row, 'display_name': row['name'], 'name': names[id(row)], 'relations': relations})
    return {**sqlalchemy, 'models': result, 'sqlalchemy_model_count': len(sqlalchemy['models'])}


def _inventory_limitations(routes: dict, models: dict) -> list[str]:
    limitations = [
        'Source discovery covers supported React/Django routes, static FastAPI HTML handlers, and Django/SQLAlchemy models. Dynamic registration and other frameworks may be missing.',
        'Discovered implementation is reference material, not approved product requirements or proof of live behavior.',
        'The ERD reports any models or relationships omitted to fit the diagram size limit.',
    ]
    for label, inventory in [('Python routes', routes), ('SQLAlchemy models', models)]:
        notes = inventory.get('limitations') or []
        if notes:
            grouped = {}
            for row in notes:
                reason = row.get('code') or row.get('reason') or 'unknown'
                count, example = grouped.get(reason, (0, row))
                grouped[reason] = (count + 1, example)
            reasons = sorted(grouped, key=lambda reason: (not any(token in reason.lower() for token in ('limit', 'budget', 'dynamic')), reason))
            examples = []
            for reason in reasons[:4]:
                count, row = grouped[reason]
                examples.append(f"{count} {reason}: {row.get('source') or 'inventory'}:{row.get('line') or 0}: {row.get('message') or row.get('reason') or reason}")
            if len(reasons) > 4:
                examples.append(f'{len(reasons)-4} additional limitation categories omitted from this summary')
            limitations.append(f"{label}: {len(notes)} discovery limitations. " + '; '.join(examples))
    return limitations


def _readme_excerpt(project_root: Path, limit: int = 2500) -> str:
    for name in ("README.md", "README", "readme.md", "AGENTS.md"):
        path = project_root / name
        if path.is_file():
            return _read_text_prefix(path, limit).strip()
    return ""


def _pages_roots(project_root: Path) -> list[Path]:
    roots: list[Path] = []
    for candidate in (
        project_root / "frontend" / "src" / "pages",
        project_root / "frontend" / "pages",
        project_root / "src" / "pages",
        project_root / "web" / "pages",
    ):
        if candidate.is_dir() and candidate.resolve().is_relative_to(project_root.resolve()) and not candidate.is_symlink():
            roots.append(candidate)
    if roots:
        return roots
    for path in _source_files(project_root):
        for parent in path.parents:
            if parent == project_root:
                break
            if parent.name == 'pages':
                if parent not in roots:
                    roots.append(parent)
                break
        if len(roots) >= 4:
            break
    return roots


def _resolve_page_file(project_root: Path, view: str) -> Path | None:
    if not view:
        return None
    needle = view.replace("\\", "/").strip("/").lower()
    variants = {
        needle,
        needle.replace("/", "_"),
        needle.split("/")[-1],
    }
    for pages_root in _pages_roots(project_root):
        for path in _iter_suffix(pages_root, (".tsx", ".jsx", ".js", ".ts"), limit=400):
            rel = path.relative_to(pages_root).with_suffix("").as_posix().lower()
            flat = rel.replace("/", "_")
            stem = path.stem.lower()
            if rel in variants or flat in variants or stem == needle.split("/")[-1]:
                return path
    return None


_TEMPLATE_TRANSLATION = re.compile(
    r"""{%\s*trans(?:late)?\s+(?P<quote>['"])(?P<label>(?:\\.|(?!(?P=quote))[^\\\r\n])*)(?P=quote)"""
    r"""(?:\s+context\s+(?:"[^"]*"|'[^']*'))?(?:\s+noop)?\s*%}"""
)
_TEMPLATE_EXPRESSION = re.compile(r"{%.*?%}|{{.*?}}|{#.*?#}", re.S)


def _clean_cue_text(value: str) -> str:
    cleaned = _TEMPLATE_TRANSLATION.sub(lambda match: match["label"], value or "")
    cleaned = _TEMPLATE_EXPRESSION.sub(" ", cleaned)
    cleaned = re.sub(r"<[^>]+>", " ", cleaned)
    return re.sub(r"\s+", " ", unescape(cleaned)).strip()


def _extract_screen_cues(source: str) -> dict[str, Any]:
    """Controls, headings, and regions that are actually in this source file."""
    fields: list[str] = []
    types: dict[str, str] = {}
    buttons: list[str] = []
    headings: list[str] = []
    links: list[dict[str, str]] = []
    regions: dict[str, str] = {}
    tables: list[str] = []

    for match in _FIELD_OPEN.finditer(source):
        attrs = {key.lower(): value for key, value in _ATTR_VALUE.findall(match.group(2))}
        label = (attrs.get("label") or "").strip()
        name = (attrs.get("name") or "").strip()
        placeholder = (attrs.get("placeholder") or "").strip()
        kind = (attrs.get("type") or "").strip().lower()
        if match.group(1).lower() == "input":
            if kind == "hidden":
                continue
            if kind in {"submit", "reset", "button", "image"}:
                action = _clean_cue_text(attrs.get("aria-label") or label or _title(name))
                if _usable_label(action) and action.lower() not in _DISMISS_LABELS and action not in buttons:
                    buttons.append(action)
                continue
        if kind not in {"email", "password", "number", "tel", "search", "url"} and name.lower() in {"email", "password", "tel", "search", "url", "number"}:
            kind = name.lower()
        shown = label or (_title(name) if name else "")
        if not shown and placeholder and _usable_label(placeholder) and "@" not in placeholder and "•" not in placeholder:
            shown = placeholder
        if not shown or not _usable_label(shown):
            continue
        if shown not in fields:
            fields.append(shown)
        if kind in {"email", "password", "number", "tel", "search", "url"}:
            types.setdefault(shown, kind)

    for match in _HEADING_TEXT.finditer(source):
        value = _clean_cue_text(match.group(1))
        if value and "{" not in value and _usable_label(value) and value not in headings:
            headings.append(value)

    for match in _ACTION_TEXT.finditer(source):
        value = _clean_cue_text(match["body"])
        if not value or len(value) < 2 or value.lower() in _DISMISS_LABELS:
            continue
        if value not in buttons and _usable_label(value):
            buttons.append(value)

    for match in _LOCAL_LINK.finditer(source):
        label = _clean_cue_text(match.group(2))
        if not _usable_label(label) or label.lower() in _DISMISS_LABELS:
            continue
        route_m = re.search(r"""(?:\bto|\bhref)\s*=\s*(?:\{)?["'](/[^"'#?\s]*)["']""", match.group(1) or "")
        route = route_m.group(1) if route_m else ""
        if any(link["label"] == label for link in links):
            continue
        links.append({"label": label, "route": route})

    for table in _TABLE_MARK.finditer(source):
        for head in _TABLE_HEAD.finditer(table.group(1)):
            value = _clean_cue_text(head.group(1))
            if value and _usable_label(value) and value not in tables:
                tables.append(value)

    for kind, body in _REGION_BLOCK.findall(source):
        inner = _clean_cue_text(body)
        label = inner[:48] if inner and _usable_label(inner[:40]) else kind.title()
        regions.setdefault(kind.lower(), label if _usable_label(label) else kind.title())
    hero = _HERO_MARK.search(source)
    if hero:
        inner = _clean_cue_text(hero.group(1))
        regions.setdefault("hero", inner[:48] if inner and _usable_label(inner[:40]) else "Hero")

    return {
        "fields": fields[:8],
        "types": types,
        "buttons": buttons[:6],
        "headings": headings[:8],
        "links": links[:4],
        "regions": regions,
        # A table's column headers, so a data page reads as a table not a blank box.
        "columns": tables[:8],
    }


def _cue_has_content(cue: dict[str, Any]) -> bool:
    return bool(
        cue.get("fields") or cue.get("buttons") or cue.get("headings")
        or cue.get("links") or cue.get("regions") or cue.get("columns")
    )


def _merge_cues(base: dict[str, Any], extra: dict[str, Any]) -> None:
    for key in ("fields", "buttons", "headings"):
        for value in extra.get(key) or []:
            if value not in base[key]:
                base[key].append(value)
    for label, kind in (extra.get("types") or {}).items():
        base["types"].setdefault(label, kind)
    for link in extra.get("links") or []:
        if not any(row["label"] == link["label"] for row in base["links"]):
            base["links"].append(link)
    for value in extra.get("columns") or []:
        base.setdefault("columns", [])
        if value not in base["columns"]:
            base["columns"].append(value)
    for kind, label in (extra.get("regions") or {}).items():
        base["regions"].setdefault(kind, label)


def _component_file(page: Path, spec: str, project_root: Path) -> Path | None:
    """Resolve one relative import. Never walks outside the linked project."""
    if not spec.startswith("."):
        return None
    raw = (page.parent / spec).resolve()
    try:
        raw.relative_to(project_root.resolve())
    except ValueError:
        return None
    suffixes = (".tsx", ".jsx", ".ts", ".js")
    candidates = [raw]
    if raw.suffix.lower() not in suffixes:
        candidates.extend(raw.with_suffix(ext) for ext in suffixes)
        candidates.extend(raw / f"index{ext}" for ext in suffixes)
    for candidate in candidates:
        resolved = candidate.resolve()
        if not resolved.is_relative_to(project_root.resolve()):
            continue
        relative = candidate.relative_to(project_root.resolve())
        if (any(part in _SKIP_DIR or part.endswith('.app') or part.startswith('.') for part in relative.parts)
                or _inside_bundled_tree(project_root.resolve(), candidate)
                or candidate.is_symlink()
                or any(parent.is_symlink() for parent in candidate.parents
                       if parent != project_root.resolve() and parent.is_relative_to(project_root.resolve()))):
            continue
        if candidate.is_file():
            return candidate
    return None


def scan_page_cues(project_root: Path, routes: list[dict[str, str]]) -> dict[str, dict[str, Any]]:
    """Extract form, button, and section cues from the page each route names.

    A thin page may render one local component (for example a contact block).
    That file is read once. Toast state and dismiss buttons are not fields.
    """
    cues: dict[str, dict[str, Any]] = {}
    root = project_root.resolve()
    route_targets = {_normalize_route(row["url"]): row for row in routes}
    for row in routes:
        if Path(row.get('source') or '').suffix.lower() not in {'.js', '.jsx', '.ts', '.tsx'}:
            # A same-named component is not evidence that a Python HTML handler
            # renders it. Template evidence comes from the handler/template link.
            continue
        page = _resolve_page_file(project_root, row.get("view") or "")
        if page is None and row.get("name"):
            page = _resolve_page_file(project_root, row["name"])
        if page is None:
            continue
        source = _read_text_prefix(page, 80_000)
        cue = _extract_screen_cues(source)
        # React Router navigation can be called from an event handler without a Link tag.
        # Resolve only static destinations already declared by the project.
        linked = {_normalize_route(link["route"]) for link in cue["links"] if link["route"]}
        binding = _NAVIGATE_BINDING.search(source)
        if binding:
            call = re.compile(rf"""(?<![\w$.]){re.escape(binding[1])}\s*\(\s*(?P<quote>['"])(?P<url>/(?!/)[^'"?#\s]*)(?P=quote)\s*(?=[,)])""")
            code = re.sub(r"(?m)^\s*//[^\n]*|/\*[\s\S]*?\*/", "", source)
            # Preserve the button label when a simple named handler contains one
            # unconditional navigation statement. Other calls stay route evidence.
            handlers = {}
            for handler in _SIMPLE_HANDLER.finditer(code):
                body = handler["block"] if handler["block"] is not None else handler["expression"]
                calls = list(call.finditer(body))
                if len(calls) != 1:
                    continue
                nav = calls[0]
                if body[body.rfind("\n", 0, nav.start()) + 1:nav.start()].strip():
                    continue
                if re.search(r"\b(?:if|else|return|switch|for|while|throw)\b", body[:nav.start()]):
                    continue
                handlers[handler[1]] = route_targets.get(_normalize_route(nav["url"]))
            button_routes: dict[str, set[str]] = {}
            for action in _ACTION_TEXT.finditer(code):
                click = _NAMED_CLICK.search(action["attrs"])
                target = handlers.get(click[1]) if click else None
                label = _clean_cue_text(action["body"])
                if label in cue["buttons"]:
                    button_routes.setdefault(label, set()).add(target["url"] if target else "")
            cue["button_routes"] = {label: route for label, urls in button_routes.items()
                                    if len(urls) == 1 and (route := next(iter(urls))) and route != row["url"]}
            linked.update(_normalize_route(url) for label, url in cue["button_routes"].items() if label in cue["buttons"][:3])
            for match in call.finditer(code):
                key = _normalize_route(match["url"])
                target = route_targets.get(key)
                if target and key != _normalize_route(row["url"]) and key not in linked:
                    cue["links"].append({"label": target["title"], "route": target["url"]})
                    linked.add(key)
        paths = [str(page.relative_to(project_root))]
        if not _cue_has_content(cue):
            used = set(_JSX_TAG.findall(source))
            followed = 0
            for name, spec in _IMPORT_DEFAULT.findall(source):
                if name not in used or _SKIP_COMPONENT.search(name):
                    continue
                child = _component_file(page, spec, root)
                if child is None or child == page:
                    continue
                child_text = _read_text_prefix(child, 80_000)
                child_cue = _extract_screen_cues(child_text)
                _merge_cues(cue, child_cue)
                if _cue_has_content(child_cue):
                    paths.append(str(child.relative_to(project_root)))
                followed += 1
                if followed >= 2 or _cue_has_content(cue):
                    break
        if not _cue_has_content(cue):
            continue
        cue["fields"] = cue["fields"][:8]
        cue["buttons"] = cue["buttons"][:6]
        cue["headings"] = cue["headings"][:8]
        cue["links"] = cue["links"][:4]
        cue["path"] = str(page.relative_to(project_root))
        cue['paths'] = paths
        cues[row["url"]] = cue
    return cues


def _usable_label(value: str) -> bool:
    text = str(value or "").strip()
    if not text or len(text) >= 40:
        return False
    if re.search(r"[{}<>/=]", text):
        return False
    if re.search(r"\b(?:w|h|min|max|p|m|px|py|pt|pb|gap|text|bg|flex|grid|animate)-\S+", text):
        return False
    if re.fullmatch(r"[\w-]+", text) and "-" in text and text.lower() not in {"sign-in", "log-in", "buy-now"}:
        return False
    return True


def _bind_field(field_name: str, models: list[dict[str, Any]], *, route_name: str = "") -> str | None:
    token = re.sub(r"[^a-z0-9]", "", field_name.lower())
    if not token or len(token) < 2:
        return None
    route_token = re.sub(r"[^a-z0-9]", "", route_name.lower())
    candidates: list[tuple[int, str]] = []
    for entity in models:
        ename = entity["name"].lower()
        for field in entity.get("fields") or []:
            fname = re.sub(r"[^a-z0-9]", "", field["name"].lower())
            if not fname:
                continue
            # Exact field names only. A 4-character prefix bound "open" to ShopSettings.openai_key.
            if token != fname:
                continue
            score = 0
            if token in _AUTH_FIELD_TOKENS:
                if any(hint in ename for hint in _AUTH_ENTITY_HINTS):
                    score -= 20
                else:
                    score += 40
            if token in {"company", "phone", "reference", "status"} and ename in {"creditpurchase", "emaillogger", "ledger"}:
                score += 15
            if route_token and (ename in route_token or route_token in ename):
                score -= 25
            if any(hint in ename for hint in (token, token[:4])):
                score -= 3
            if route_token and any(noise in ename for noise in ("blog", "emailtemplate", "banner", "mailer")):
                if not (ename in route_token or route_token in ename):
                    score += 20
            candidates.append((score, f"{entity['name']}.{field['name']}"))
    if not candidates:
        return None
    candidates.sort(key=lambda row: (row[0], row[1]))
    best_score, best = candidates[0]
    if token in _AUTH_FIELD_TOKENS and best_score >= 20:
        return None
    if best_score >= 15:
        return None
    return best


def _primary_routes(routes: list[dict[str, str]], *, limit: int = 14) -> list[dict[str, str]]:
    ranked = sorted(
        routes,
        key=lambda row: (_GROUP_RANK.get(row["group"], 50), 0 if row["name"] in {"login", "register", "home"} else 1, row["url"]),
    )
    return ranked[:limit]


def _source_cues(cues: dict[str, dict[str, Any]] | None) -> dict[str, dict[str, Any]]:
    return {url: cue for url, cue in (cues or {}).items() if not cue.get('synthetic')}


def _observed_cues(context: dict[str, Any]) -> dict[str, dict[str, Any]]:
    # Multiple source files are observations, not proof of one live rendered form.
    observed = {}
    for collection in (context.get('template_cues'), context.get('cues')):
        for url, cue in _source_cues(collection).items():
            previous = observed.get(url, {})
            merged = {**previous, **cue}
            for key in ('fields', 'labels', 'buttons', 'headings', 'links'):
                values = []
                for value in [*(previous.get(key) or []), *(cue.get(key) or [])]:
                    if value not in values:
                        values.append(value)
                merged[key] = values
            paths = list(previous.get('paths') or ([previous['path']] if previous.get('path') else []))
            for path in cue.get('paths') or ([cue['path']] if cue.get('path') else []):
                if path not in paths:
                    paths.append(path)
            merged['paths'] = paths
            if paths:
                merged['path'] = paths[0]
            conflicts = list(previous.get('evidence_conflicts') or [])
            for key in ('types', 'regions'):
                values = dict(previous.get(key) or {})
                for name, value in (cue.get(key) or {}).items():
                    conflict = f'{key}:{name}'
                    if conflict in conflicts:
                        continue
                    if name in values and values[name] != value:
                        values.pop(name)
                        conflicts.append(conflict)
                    else:
                        values[name] = value
                merged[key] = values
            merged['evidence_conflicts'] = conflicts
            observed[url] = merged
    return observed


def build_brief(
    *,
    project_name: str,
    project_root: Path,
    routes: list[dict[str, str]],
    models: list[dict[str, Any]],
    cues: dict[str, dict[str, Any]] | None = None,
) -> str:
    cues = _source_cues(cues)
    groups: dict[str, list[str]] = {}
    for row in routes:
        groups.setdefault(row["group"], []).append(f"`{row['url']}` ({row['title']})")
    apps = sorted({row["app"] for row in models})
    readme = _readme_excerpt(project_root)
    top_models = sorted(models, key=lambda row: (-len(row.get("fields") or []), row["name"]))[:12]
    lines = [
        "# Outcome brief",
        "",
        "## Outcome",
        "",
        f"Operate and evolve **{project_name}** from the linked codebase at `{project_root}`.",
        "",
        "## Product surfaces observed",
        "",
    ]
    if groups:
        for group, items in groups.items():
            lines.append(f"### {group}")
            lines.extend(f"- {item}" for item in items[:14])
            lines.append("")
    else:
        lines.extend(["- No route table was detected in this project yet.", ""])
    lines.extend(
        [
            "## Domain models observed",
            "",
            f"- {len(models)} model classes across: {', '.join(f'`{app}`' for app in apps) or 'none detected'}",
            "",
        ]
    )
    if top_models and any(row.get("fields") for row in top_models):
        lines.append("### Key entities")
        for entity in top_models:
            if not entity.get("fields"):
                continue
            field_names = ", ".join(f"`{field['name']}`" for field in entity["fields"][:6])
            lines.append(f"- `{entity['name']}` (`{entity['app']}`): {field_names}")
        lines.append("")
    if cues:
        lines.extend(
            [
                "## UI surfaces inspected",
                "",
                f"- {len(cues)} route {'page' if len(cues) == 1 else 'pages'} resolved to source with observed headings, controls or links",
                "",
            ]
        )
    lines.extend(
        [
            "## Boundaries",
            "",
            "- In scope: journeys and domain objects present in first-party routes and models",
            "- Out of scope for this scan: inventing features, vendor dumps, and generated assets",
            "",
        ]
    )
    if readme:
        lines.extend(["## Project notes", "", readme, ""])
    return "\n".join(lines).rstrip() + "\n"


def build_prd(*, project_name: str, routes: list[dict[str, str]], models: list[dict[str, Any]] | None = None) -> str:
    lines = [
        "# Product requirements",
        "",
        "## Outcome",
        "",
        f"Deliver the live journeys for **{project_name}** as defined by the current application routes and domain models.",
        "",
        "## Users",
        "",
        "- Actors and permissions are not established by a route/model scan. Confirm who uses each journey and what they may do.",
        "",
        "## Requirements",
        "",
    ]
    for index, row in enumerate(_primary_routes(routes, limit=45), start=1):
        lines.append(f"- FR-{index:03d}: Support `{row['url']}` ({row['title']}, {row['group']})")
    if not routes:
        lines.append("No page routes were discovered. Confirm the primary user journeys before drafting requirements.")
    if models:
        domain_lines = []
        for entity in sorted(models, key=lambda row: row["name"])[:20]:
            fields = entity.get("fields") or []
            if not fields:
                continue
            required = ", ".join(f"`{field['name']}`" for field in fields[:5])
            domain_lines.append(f"- Observed `{entity['name']}` fields include {required}. Confirm their intended constraints before approval.")
        if domain_lines:
            lines.extend(["", "## Domain constraints", ""])
            lines.extend(domain_lines)
    lines.extend(["", "## Open questions", "", "- Which routes are deprecated vs actively used?", ""])
    return "\n".join(lines)


def build_frac(
    *,
    routes: list[dict[str, str]],
    models: list[dict[str, Any]] | None = None,
    cues: dict[str, dict[str, Any]] | None = None,
) -> str:
    primary = _primary_routes(routes, limit=14)
    lines = ["# Functional requirements and acceptance criteria", ""]
    guidance = [
        "## Global UX and UI acceptance gate",
        "",
        "Interface source of truth: global `ui-ux-principles` skill > `UX Principles` and `UI Principles`.",
        "Completion source of truth: global `completion-protocol` skill.",
        "",
        "Every user-facing screen must include all applicable Given / When / Then criteria from the canonical FRAC template and pass the global Pre-ship Check. The feature is incomplete until they pass.",
        "Every affected surface must appear in the completion coverage ledger with fresh evidence or an explicitly approved exclusion. Negative-space checks and complete end-to-end journeys are mandatory before a complete verdict.",
        "",
        "- UI-AC-001: Given the feature includes an entity list on desktop, when the list loads, then a table provides search, filters, sorting, pagination, and relevant bulk actions.",
        "- UI-AC-002: Given the feature includes an entity list on mobile, when the mobile breakpoint is reached, then the table becomes cards without losing actions or state.",
        "- UI-AC-003: Given the feature includes create and edit, when either action opens, then both use the same form component with record-specific initial values.",
        "- UI-AC-004: Given a form has five or fewer fields and no nested data, when it opens, then it uses a modal.",
        "- UI-AC-005: Given a form has more than five fields without complex related data, when it opens, then it uses a page or side drawer, and a chosen drawer becomes a full-screen sheet on mobile.",
        "- UI-AC-006: Given a record has tabs, nested items, or related lists, when it opens for editing, then it uses a full page.",
        "- UI-AC-007: Given an entity list is empty, when it loads, then it explains what belongs there and offers the single primary action.",
        "- UI-AC-008: Given a list or record is loading, when data is pending, then skeletons preserve the page layout.",
        "- UI-AC-009: Given a list or record fails to load, when the error appears, then it remains visible with a retry action.",
        "- UI-AC-010: Given filters, sort, page, or the open record changes, when the URL is copied or refreshed, then the same state is restored.",
        "- UI-AC-011: Given a save succeeds, when the form closes, then the user returns to the originating view with the changed record visible and briefly highlighted.",
        "- UI-AC-012: Given a reversible single-record delete succeeds, when feedback appears, then the record is soft deleted and an automatically disappearing Undo toast is available.",
        "- UI-AC-013: Given an irreversible or bulk delete is initiated, when confirmation appears, then it names the consequence and destructive styling is used.",
        "- UI-AC-014: Given a destructive action is at scale, when the typed record name does not match, then execution remains blocked.",
        "- UI-AC-015: Given the feature includes a modal, when it opens, then it was user-triggered for a focused short task rather than information that can live on the page, and no second modal can open from it.",
        "- UI-AC-016: Given the page first loads, when no user action has occurred, then no popup or modal opens.",
        "- UI-AC-017: Given a modal has no unsaved changes, when Escape is pressed or the user clicks outside, then it closes.",
        "- UI-AC-018: Given a modal has unsaved changes, when Escape is pressed or the user clicks outside, then a warning appears and the modal remains open.",
        "- UI-AC-019: Given a modal is open, when the user navigates by keyboard, then focus stays inside it.",
        "- UI-AC-020: Given a modal closes, when focus is restored, then it returns to the triggering element.",
        "- UI-AC-021: Given a modal presents actions, when it renders, then Cancel is on the left, a specific primary verb is on the right, and labels such as OK and Yes are absent.",
        "- UI-AC-022: Given an action succeeds, when feedback appears, then it is an automatically disappearing success toast.",
        "- UI-AC-023: Given an error occurs, when feedback appears, then it remains visible until dismissed or fixed and browser alert and confirm dialogs are absent.",
        "- UI-AC-024: Given a page renders, when its header is visible, then it shows the title and at most one primary action in the top right.",
        "- UI-AC-025: Given a view is styled, when its computed values are inspected, then spacing, color, type, and radius use design tokens.",
        "- UI-AC-026: Given permissions are evaluated, when the view renders, then unauthorized actions are hidden and temporarily unavailable actions are disabled with an explanatory tooltip.",
        "- UI-AC-027: Given a table contains numbers, currency, dates, or times, when cells render, then numbers and currency are right-aligned and dates and times use the application format.",
        "- UI-AC-028: Given a keyboard-only user traverses the view, when controls receive focus, then every labelled control is reachable, focus is visible, and contrast meets WCAG AA.",
        "- UI-AC-029: Given the same action is repeated from the same state, when it completes, then it produces the same result in the same place without surprise navigation or layout shift.",
        "- UI-AC-030: Given a screen is defined, when its purpose is reviewed, then it performs one job and does not merge list, create, edit, and detail views.",
        "- UI-AC-031: Given a CRUD screen is implemented, when its controls are inspected, then forms are not embedded in lists and edit-in-place or expanding-row forms are absent unless explicitly required.",
        "- UI-AC-032: Given a user completes an action, when the result appears, then location, available actions, and outcome feedback are clear.",
        "- UI-AC-033: Given a task can be completed safely in fewer steps, when the flow is reviewed, then unnecessary clicks are removed.",
        "- UI-AC-034: Given a tab, page, or modal title is visible, when its content renders, then the same label is not repeated in headings, breadcrumbs, cards, body copy, or button text.",
        "- UI-AC-035: Given information and actions render in a view, when the screen is inspected, then counts, summaries, subtitles, and primary actions are not duplicated.",
        "- UI-AC-036: Given a screen is complete, when every visual element is reviewed, then generic heroes, gratuitous icons, gradient cards, stock illustrations, emoji, and welcome copy are absent unless explicitly required.",
        "- UI-AC-037: Given content is grouped, when containment is inspected, then it uses one wrapper level unless another is structurally necessary.",
        "- UI-AC-038: Given labels and supporting text render, when copy is reviewed, then it is short and functional without placeholder marketing or repeated helper text.",
        "- UI-AC-039: Given the requirements do not request analytics, when the view renders, then unsolicited dashboards, statistics widgets, and charts are absent.",
        "- UI-AC-040: Given whitespace is visible, when spacing is inspected, then it comes from design tokens rather than accumulated padding.",
        "- UI-AC-041: Given the screen is ready to ship, when the global Pre-ship Check is run, then every yes answer is fixed before completion.",
        "- COMPLETE-AC-001: Given the requested outcome spans multiple surfaces, states, data sources, or journeys, when planning finishes, then every reasonably affected item appears in the scope inventory rather than only the examples named in the request.",
        "- COMPLETE-AC-002: Given implementation is ready for review, when coverage is reconciled, then every inventory item is verified with fresh evidence or explicitly excluded with user approval and a reason.",
        "- COMPLETE-AC-003: Given review begins, when the negative-space audit runs, then it searches for omitted routes, records, states, content sources, integrations, outputs, and legacy behavior relevant to the requested outcome.",
        "- COMPLETE-AC-004: Given the feature crosses a user or system boundary, when end-to-end verification runs, then the complete journey passes across every affected boundary rather than only isolated components.",
        "- COMPLETE-AC-005: Given any inventory item is blocked, unverified, or excluded without approval, when completion is evaluated, then the manifest verdict is incomplete and names the remaining work.",
        "",
    ]
    if not primary:
        lines.extend(["No page routes were discovered. Review the project route inventory or add the requirements from a reviewed plan.", ""])
        return "\n".join([*lines, *guidance])
    models = models or []
    cues = _source_cues(cues)
    numbered = list(enumerate(primary, start=1))
    # Keep the route's requirement ID while bringing sections with control evidence forward.
    numbered.sort(key=lambda pair: not _has_control_evidence(cues.get(pair[1]["url"], {})))
    for index, row in numbered:
        cue = cues.get(row["url"]) or {}
        lines.extend(
            [
                f"## FR-{index:03d} {row['title']}",
                "",
                f"Route `{row['url']}`",
                "",
            ]
        )
        paths = cue.get('paths') or ([cue['path']] if cue.get('path') else [])
        if paths:
            lines.extend(['Observed controls: ' + ', '.join(f'`{path}`' for path in paths), ''])
        if cue.get('evidence_conflicts'):
            lines.extend(['Source observations disagree on ' + ', '.join(cue['evidence_conflicts']) + '. Confirm the intended controls before approval.', ''])
        if not _has_control_evidence(cue):
            lines.extend(["No form fields or actions were observed for this route.", ""])
        field_count, action_count = len(cue.get('fields') or []), len(cue.get('buttons') or [])
        if field_count > 4 or action_count > 2:
            lines.extend([f'This draft shows {min(4, field_count)} of {field_count} recorded fields and {min(2, action_count)} of {action_count} recorded actions. Review the remaining controls in the cited sources.', ''])
        lines.append(f"- AC-{index:03d}.1: Given the intended actor and access rules are confirmed, when `{row['url']}` is opened within those rules, then the {row['title']} experience is available without a server error.")
        ac = 2
        for field in (cue.get("fields") or [])[:4]:
            bind = _bind_field(field, models, route_name=row["name"])
            detail = f" (suggested binding: `{bind}`; confirm before approval)" if bind else ""
            lines.append(
                f"- AC-{index:03d}.{ac}: Given the {row['title']} form, when the user provides a valid `{_title(field)}`{detail}, then the value is accepted by the page."
            )
            ac += 1
        if cue.get("fields"):
            lines.extend(
                [
                    f"- AC-{index:03d}.{ac}: Given the {row['title']} form contains an invalid value, when the field loses focus or the form is submitted, then an inline error appears beside the field and the user's input remains.",
                    f"- AC-{index:03d}.{ac + 1}: Given the {row['title']} form has unsaved changes, when the user closes it or navigates away, then an unsaved-changes warning appears and the form remains open until the user explicitly saves or discards.",
                    f"- AC-{index:03d}.{ac + 2}: Given create and edit are available for {row['title']}, when either action opens, then both use the same form component and the container follows the global `ui-ux-principles` skill's Fixed CRUD flow.",
                    f"- AC-{index:03d}.{ac + 3}: Given the {row['title']} form is presented in a modal, when it opens and closes, then focus is trapped while open and returns to the triggering element on close, with no stacked modal.",
                    f"- AC-{index:03d}.{ac + 4}: Given a {row['title']} save succeeds, when the form closes, then the user returns to the originating view with the changed record visible and briefly highlighted.",
                ]
            )
            ac += 5
        for button in (cue.get("buttons") or [])[:2]:
            lines.append(
                f"- AC-{index:03d}.{ac}: Given the {row['title']} page, when the user activates `{button}`, then the expected navigation or submit action runs."
            )
            ac += 1
        lines.append("")
    lines.extend(["## Discovery scope", "",
                  f"Draft from source discovery. This draft covers {len(primary)} of {len(routes)} routes included in the scan. "
                  "These observations need product review before approval.", ""])
    return "\n".join([*lines, *guidance])


def _has_control_evidence(cue: dict[str, Any]) -> bool:
    return bool(cue.get("fields") or cue.get("buttons"))


def _project_acceptance_criteria(frac: str) -> list[str]:
    return re.findall(r"(?m)^- AC-\d+\.(\d+):", frac)


def build_erd(models: list[dict[str, Any]]) -> str:
    if not models:
        return (
            "erDiagram\n"
            "    NO_MODELS_DETECTED {\n"
            "        string note\n"
            "    }\n"
        )
    lines = ["erDiagram\n"]
    remaining = _MAX_ERD_CHARS - len(lines[0]) - 200  # Reserve room for the coverage comment and sidecar envelope.
    names = {row["name"]: re.sub(r"[^A-Za-z0-9_]", "", row["name"]) or "Entity" for row in models}
    included = set()
    table_metadata = {}
    for entity in sorted(models, key=lambda row: (row["app"], row["name"])):
        name = entity["name"]
        fields, field_metadata = [], {}
        for field in entity.get("fields") or []:
            field_name = re.sub(r"[^A-Za-z0-9_]", "", field["name"]) or "field"
            keys = " PK" if field.get("primary_key") is True else " UK" if field.get("unique") is True else ""
            fields.append(f"        {field['mermaid']} {field_name}{keys}\n")
            if type(field.get("nullable")) is bool:
                field_metadata[field_name] = {"nullable": field["nullable"]}
        block = f"    {names[name]} {{\n{''.join(fields)}    }}\n" if fields else f"    {names[name]} {{}}\n"
        metadata = {names[name]: {"fields": field_metadata}} if field_metadata else {}
        size = len(block) + (len(json.dumps(metadata, separators=(",", ":"))) if metadata else 0)
        if size <= remaining:
            lines.append(block)
            remaining -= size
            included.add(name)
            table_metadata.update(metadata)
    edges: dict[str, tuple[str, str]] = {}
    for entity in models:
        owner = entity["name"]
        for rel in entity["relations"]:
            target = rel["target"]
            if target not in names:
                continue
            kind = rel["kind"]
            field = re.sub(r"[^A-Za-z0-9_]", "", rel["field"]) or "rel"
            target_cardinality = "o|" if rel.get("nullable") is True else "||"
            if kind == "ManyToManyField":
                edge = f"    {names[owner]} }}o--o{{ {names[target]} : {field}\n"
            elif kind == "OneToOneField":
                edge = f"    {names[owner]} ||--{target_cardinality} {names[target]} : {field}\n"
            else:
                edge = f"    {names[owner]} }}o--{target_cardinality} {names[target]} : {field}\n"
            edges[edge] = (owner, target)
    displayed_edges = 0
    for edge, (owner, target) in sorted(edges.items()):
        if owner in included and target in included and len(edge) <= remaining:
            lines.append(edge)
            remaining -= len(edge)
            displayed_edges += 1
    if len(included) < len(models) or displayed_edges < len(edges):
        lines.insert(1, f"    %% Diagram size limit: showing {len(included)} of {len(models)} discovered models "
                        f"and {displayed_edges} of {len(edges)} relationships between them.\n")
    if table_metadata:
        sidecar = json.dumps({"v": 1, "tables": table_metadata}, separators=(",", ":"), sort_keys=True)
        lines.append(f"    %% decisions-erd: {sidecar}\n")
    return "".join(lines)


def _emit_links(screen: list[str], links: list[dict[str, str]]) -> None:
    for link in links[:4]:
        label = _quote(link.get("label") or "")
        route = _wire_route(str(link.get("route") or "")) or ""
        if route.startswith("/") and "*" not in route:
            screen.append(f'    link "{label}" route="{_quote(route)}"')
        elif label:
            screen.append(f'    link "{label}"')


def _screen_lines(
    row: dict[str, str],
    *,
    models: list[dict[str, Any]],
    cues: dict[str, dict[str, Any]],
    fr_id: str | None,
) -> list[str]:
    """One route screen from that route's own template cues.

    Missing cues stay an empty state. Sibling routes are not borrowed, and
    synthetic model fields are not drawn as if they were the page.
    """
    cue = dict(cues.get(row["url"]) or {})
    if cue.get("synthetic"):
        cue = {}
    title = _quote(row["title"])
    route = _wire_route(row["url"])
    screen = [
        f'screen "{title}" device=desktop' + (f' route="{_quote(route)}"' if route else ""),
        "  stack",
    ]
    regions = cue.get("regions") or {}
    # Every landmark the cue found belongs in the stencil, not just header/hero:
    # a page whose only cue was a <section> or <nav> rendered as an empty box.
    for landmark in ("header", "nav", "hero", "main", "aside", "section"):
        if regions.get(landmark):
            # The wire DSL calls an <aside> a sidebar; "aside" fails the whole flows document.
            component = "sidebar" if landmark == "aside" else landmark
            screen.append(f'    {component} "{_quote(str(regions[landmark])[:48])}"')
    screen.append(f'    heading "{title}"')
    fields = list(cue.get("fields") or [])[:6]
    buttons = list(cue.get("buttons") or [])[:3]
    headings: list[str] = []
    for heading in cue.get("headings") or []:
        if heading.lower() == str(row["title"]).lower():
            continue
        headings.append(heading)
        if len(headings) >= 6:
            break
    types = cue.get("types") or {}
    links = list(cue.get("links") or [])
    button_routes = cue.get("button_routes") or {}
    def emit_button(button: str, index: int, indent: str) -> None:
        req = f" requirement={fr_id}" if fr_id and index == 0 else ""
        variant = " variant=primary" if index == 0 else ""
        target = _wire_route(button_routes.get(button, ""))
        destination = f' route="{_quote(target)}"' if target else ""
        screen.append(f'{indent}button "{_quote(button)}"{variant}{req}{destination}')

    if fields:
        screen.append(f'    form "{title}"')
        for field in fields:
            bind = _bind_field(field, models, route_name=row["name"])
            kind = types.get(field) or ""
            extra = f" type={kind}" if kind else ""
            bind_attr = f" bind={bind}" if bind else ""
            screen.append(f'      input "{_quote(field)}"{extra}{bind_attr}')
        for index, button in enumerate(buttons):
            emit_button(button, index, "      ")
        _emit_links(screen, links)
    else:
        for heading in headings:
            screen.append(f'    section "{_quote(heading)}"')
        # A table is a component: its column headers are the cue. Without this a
        # data page had a cue and still rendered as an empty box.
        columns = [str(c) for c in (cue.get("columns") or [])][:6]
        if columns:
            screen.append("    table")
            for column in columns:
                screen.append(f'      column "{_quote(column)}"')
        for index, button in enumerate(buttons):
            emit_button(button, index, "    ")
        _emit_links(screen, links)
        if not headings and not buttons and not links and not columns and not regions:
            screen.append('    text "No fields or sections were found in this route\'s own template."')
    if regions.get("footer"):
        screen.append(f'    footer "{_quote(str(regions["footer"])[:48])}"')
    return screen


def build_flows(
    routes: list[dict[str, str]],
    *,
    project_name: str,
    models: list[dict[str, Any]] | None = None,
    cues: dict[str, dict[str, Any]] | None = None,
    layouts: dict[str, dict[str, list[str]]] | None = None,
    extra_screens: list[list[str]] | None = None,
) -> str:
    """Wire DSL: overview map plus one screen per route.

    A route with a captured layout is drawn from it (layout v2: the real page's regions,
    columns, gaps and widths); any other route is drawn from its cues.
    """
    models = models or []
    cues = cues or {}
    layouts = layouts or {}
    if not routes:
        return (
            'screen "No routes found" device=desktop layer=guidance\n'
            "  stack\n"
            '    heading "No route table detected"\n'
            '    text "No supported first-party page routes were discovered. Dynamic registration may need explicit planning."\n'
        )
    groups: dict[str, list[dict[str, str]]] = {}
    for row in routes:
        groups.setdefault(row["group"], []).append(row)

    chunks: list[str] = []
    overview = [
        f'screen "Overview · {_quote(project_name)}" device=desktop layer=guidance',
        "  stack",
        f'    heading "{_quote(project_name)} journey map"',
        f'    text "{len(routes)} routes observed from the project route table."',
    ]
    for group, items in groups.items():
        overview.append(f'    heading "{_quote(group)}"')
        for row in items[:12]:
            route = _wire_route(row["url"])
            overview.append(f'    link "{_quote(row["title"])}"' + (f' route="{_quote(route)}"' if route else ""))
    chunks.append("\n".join(overview))
    # The flow map and the base template stencil sit right after the overview.
    for extra in extra_screens or []:
        if extra:
            chunks.append("\n".join(extra))

    fr_by_url = {}
    primary = _primary_routes(routes, limit=14)
    for index, row in enumerate(primary, start=1):
        fr_by_url[row["url"]] = f"FR-{index:03d}"

    head_chunks = list(chunks)
    route_urls = [row["url"] for row in routes]

    def _chunks_for(tier: str | None, limit_layouts: int) -> list[str]:
        out = list(head_chunks)
        used = 0
        for row in routes[:55]:
            captured = (captured_for(layouts, row["url"], route_urls) or {}) if tier is not None and used < limit_layouts else {}
            lines = None
            if captured:
                choices = [t for t in sorted(captured, key=int, reverse=True) if int(t) <= int(tier)]
                lines = captured[choices[0]] if choices else None
            if lines:
                used += 1
                screen = _layout_screen_lines(row, lines, models=models, fr_id=fr_by_url.get(row["url"]))
            else:
                screen = _screen_lines(row, models=models, cues=cues, fr_id=fr_by_url.get(row["url"]))
            out.append("\n".join(screen))
        return out

    # The wire is one document with a size limit: use the richest layout tier that fits.
    chunks = _chunks_for(None, 0)
    if layouts:
        for tier, limit in (("300", 999), ("150", 999), ("80", 999), ("40", 999), ("20", 999), ("20", 40), ("20", 20), ("20", 10), ("20", 0)):
            candidate = _chunks_for(tier, limit)
            chunks = candidate
            if len("\n\n".join(candidate) + "\n") <= _MAX_WIRE_CHARS:
                break
    text_out = "\n\n".join(chunks) + "\n"
    if len(text_out) > _MAX_WIRE_CHARS:
        # ponytail: drop trailing screens first if wire DSL nears validator limit
        while len(chunks) > 8 and len("\n\n".join(chunks) + "\n") > _MAX_WIRE_CHARS:
            chunks.pop()
        text_out = "\n\n".join(chunks) + "\n"
    return text_out


def render_artifacts(context: dict[str, Any]) -> dict[str, str]:
    cues = _observed_cues(context)
    artifacts = {
        "brief": build_brief(
            project_name=context["project_name"],
            project_root=Path(context["project_root"]),
            routes=context["routes"],
            models=context["models"],
            cues=cues,
        ),
        "prd": build_prd(
            project_name=context["project_name"],
            routes=context["routes"],
            models=context["models"],
        ),
        "frac": build_frac(
            routes=context["routes"],
            models=context["models"],
            cues=cues,
        ),
        "architecture": build_erd(context["models"]),
        "flows": build_flows(
            context["routes"],
            project_name=context["project_name"],
            models=context["models"],
            cues=cues,
            layouts=context.get("layouts"),
            extra_screens=context.get("extra_screens"),
        ),
    }
    for kind in ('brief', 'prd'):
        heading, _, body = artifacts[kind].partition('\n')
        artifacts[kind] = heading + '\n\n**Draft from source discovery.** These observations need product review before approval.\n' + body
    if context.get('_model_inventory') is not None and context.get('_python_routes') is not None:
        limitations = _inventory_limitations(context['_python_routes'], context['_model_inventory'])
        artifacts['brief'] += '\n## Discovery coverage\n\n' + '\n'.join(f'- {value}' for value in limitations) + '\n'
    return artifacts


def assess_artifacts(artifacts: dict[str, str], context: dict[str, Any]) -> list[dict[str, str]]:
    """Return concrete gaps. Empty list means this pass is adequate for deterministic depth."""
    gaps: list[dict[str, str]] = []
    models = context.get("models") or []
    routes = context.get("routes") or []
    cues = _observed_cues(context)
    depth = int(context.get("depth") or 0)

    entities_with_real_fields = sum(1 for row in models if row.get("fields"))
    if models and entities_with_real_fields == 0 and depth < 1:
        gaps.append({"artifact": "architecture", "code": "model_fields", "detail": "ERD entities lack scalar fields"})

    flows = artifacts.get("flows") or ""
    form_count = flows.count("\n    form ")
    bind_count = flows.count(" bind=")
    if routes and form_count == 0 and depth < 2:
        gaps.append({"artifact": "flows", "code": "page_cues", "detail": "Wireframes have no forms from page inspection"})
    elif routes and cues and bind_count == 0 and any(row.get("fields") for row in models) and depth < 3:
        # Auth-only forms may intentionally omit binds when no User model exists.
        non_auth_fields = [
            field
            for cue in cues.values()
            for field in cue.get("fields") or []
            if re.sub(r"[^a-z0-9]", "", field.lower()) not in _AUTH_FIELD_TOKENS
        ]
        if non_auth_fields:
            gaps.append({"artifact": "flows", "code": "bindings", "detail": "Deep screens lack ERD bindings"})

    frac = artifacts.get("frac") or ""
    if routes and not any(number != "1" for number in _project_acceptance_criteria(frac)):
        code = "page_cues" if depth < 2 else "rich_acs"
        gaps.append({"artifact": "frac", "code": code, "detail": "FRAC needs project-specific field or action criteria"})

    prd = artifacts.get("prd") or ""
    if models and "## Domain constraints" not in prd and any(row.get("fields") for row in models) and depth < 2:
        gaps.append({"artifact": "prd", "code": "domain_constraints", "detail": "PRD missing domain field constraints"})

    brief = artifacts.get("brief") or ""
    if models and "### Key entities" not in brief and any(row.get("fields") for row in models) and depth < 2:
        gaps.append({"artifact": "brief", "code": "key_entities", "detail": "Brief missing key entity field summary"})
    if cues and "## UI surfaces inspected" not in brief and depth < 3:
        gaps.append({"artifact": "brief", "code": "ui_surfaces", "detail": "Brief missing UI inspection summary"})

    # Domain journeys should not stay as nav-only shells once models exist.
    domain_routes = [row for row in routes if row["group"] in {"Auction", "Commerce", "Logistics", "Sport"}]
    if domain_routes and any(row.get("fields") for row in models) and depth < 3:
        shallow_domain = 0
        for row in domain_routes[:12]:
            # Heuristic: a deep screen mentions the route and a form nearby.
            marker = f'route="{row["url"]}"'
            pos = flows.find(marker)
            if pos < 0:
                shallow_domain += 1
                continue
            window = flows[pos : pos + 400]
            if "\n    form " not in window:
                shallow_domain += 1
        if shallow_domain >= max(2, len(domain_routes[:12]) // 2):
            gaps.append(
                {
                    "artifact": "flows",
                    "code": "domain_wireframes",
                    "detail": f"{shallow_domain} domain screens still lack forms",
                }
            )

    return gaps


def synthesize_domain_cues(
    routes: list[dict[str, str]],
    models: list[dict[str, Any]],
    cues: dict[str, dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """When a domain route has no page cues, borrow fields from matching models."""
    enriched = dict(cues)
    for row in routes:
        if row["url"] in enriched:
            continue
        if row["group"] not in {"Auction", "Commerce", "Logistics", "Sport", "Ops"}:
            continue
        token = re.sub(r"[^a-z0-9]", "", row["name"].lower())
        parts = [part for part in re.findall(r"[a-z]+", row["name"].lower()) if len(part) >= 4]
        matches = []
        for entity in models:
            ename = re.sub(r"[^a-z0-9]", "", entity["name"].lower())
            if not entity.get("fields"):
                continue
            # Require real name overlap — never "any model in a vaguely related app".
            if ename in token or token in ename or any(part in ename or ename in part for part in parts):
                score = 0 if ename in token or token in ename else 2
                matches.append((score, entity))
        if not matches:
            continue
        matches.sort(key=lambda item: (item[0], -len(item[1].get("fields") or []), item[1]["name"]))
        entity = matches[0][1]
        enriched[row["url"]] = {
            "path": entity.get("source") or "",
            "fields": [field["name"] for field in entity["fields"][:6]],
            "labels": [],
            "buttons": ["Save", "Continue"],
            "synthetic": True,
            "entity": entity["name"],
        }
    return enriched


def deepen_context(context: dict[str, Any], gaps: list[dict[str, str]]) -> dict[str, Any]:
    """Close gaps by pulling more evidence from the project. Mutates and returns context."""
    root = Path(context["project_root"])
    codes = {gap["code"] for gap in gaps}
    if "model_fields" in codes or "domain_constraints" in codes or "key_entities" in codes or "bindings" in codes:
        context["models"] = context.get('_model_inventory', {}).get('models') or _model_inventory(root, iter_sitemap_sources(root))['models']
    if "page_cues" in codes or "bindings" in codes or "rich_acs" in codes or "ui_surfaces" in codes:
        context["cues"] = scan_page_cues(root, context["routes"])
    if "domain_wireframes" in codes:
        if not any(row.get("fields") for row in context["models"]):
            context["models"] = context.get('_model_inventory', {}).get('models') or _model_inventory(root, iter_sitemap_sources(root))['models']
        if not context.get("cues"):
            context["cues"] = scan_page_cues(root, context["routes"])
        context["cues"] = synthesize_domain_cues(context["routes"], context["models"], context.get("cues") or {})
    context["depth"] = int(context.get("depth") or 0) + 1
    return context

def build_plan(
    project_root: Path | str,
    *,
    project_name: str = "",
    max_passes: int = 4,
) -> dict[str, Any]:
    """Inventory, then iterate render → assess → deepen until adequate."""
    root = Path(project_root).expanduser().resolve()
    name = project_name or root.name
    from distr.core.planning.python_routes import inventory_django_admin_screens, inventory_fastapi_routes
    source_files = iter_sitemap_sources(root) if root.is_dir() else []
    python_files = [path for path in source_files if path.suffix == '.py']
    python_routes = inventory_fastapi_routes(root, python_files)
    django_admin_screens = inventory_django_admin_screens(root, python_files)
    model_inventory = _model_inventory(root, python_files)
    scanned_routes = list(scan_frontend_routes(root))
    existing_paths = {
        _normalize_route(str(r.get("url") or r.get("route") or r.get("path") or ""))
        for r in scanned_routes
        if isinstance(r, dict)
    }
    for scr in django_admin_screens:
        route_url = _normalize_route(str(scr.get("route") or scr.get("url") or ""))
        if not route_url or route_url in existing_paths:
            continue
        existing_paths.add(route_url)
        scr_name = str(scr.get("id") or scr.get("name") or route_url.strip("/").replace("/", "_") or "admin")
        scr_title = str(scr.get("title") or scr.get("label") or _title(scr_name))
        scanned_routes.append({
            **scr,
            "url": route_url,
            "name": scr_name,
            "title": scr_title,
            "view": str(scr.get("view") or "django.contrib.admin"),
            "group": str(scr.get("group") or _group_for_route(route_url, scr_name)),
            "source": str(scr.get("source") or "django-admin"),
        })
    context: dict[str, Any] = {
        "project_root": str(root),
        "project_name": name,
        "routes": scanned_routes,
        "models": [{**row, 'fields': []} for row in model_inventory['models']],
        '_model_inventory': model_inventory,
        '_python_routes': python_routes,
        '_django_admin_screens': django_admin_screens,
        "cues": {},
        "depth": 0,
    }
    context["widen"] = widen_routes_with_sitemap(root, context["routes"], context)
    context["captured_cues"] = _apply_captured_cues(root, context)
    context["layouts"] = _captured_page_layouts(root)
    context["extra_screens"] = _flow_and_base_screens(root, name)
    # If the operator has said where the app is served, read the pages whose
    # source describes them poorly (i18n, client-rendered). Off unless configured.
    try:
        from distr.core.settings import load_settings_from_db

        base_url = str((load_settings_from_db() or {}).get("planning_dev_server_url") or "").strip()
        if base_url:
            context["dom_enriched"] = enrich_cues_from_dom(context, base_url)
    except Exception:
        logger.debug("scan: DOM enrichment skipped", exc_info=True)
    context["routes"] = [row for row in context["routes"]
                         if not _is_junk_page(row.get("url"), row.get("title") or row.get("name"))]
    # Collect every supported source before judging depth. An HTML form is not
    # evidence that the React component at the same route has been inspected.
    context['cues'] = scan_page_cues(root, context['routes'])
    passes: list[dict[str, Any]] = []
    artifacts = render_artifacts(context)
    for pass_index in range(max_passes):
        gaps = assess_artifacts(artifacts, context)
        passes.append(
            {
                "pass": pass_index,
                "depth": context["depth"],
                "gaps": gaps,
                "stats": {
                    "routes": len(context["routes"]),
                    "models": len(context["models"]),
                    "models_with_fields": sum(1 for row in context["models"] if row.get("fields")),
                    "cues": len(_observed_cues(context)),
                    "flow_forms": artifacts["flows"].count("\n    form "),
                    "flow_binds": artifacts["flows"].count(" bind="),
                    "frac_acs": len(_project_acceptance_criteria(artifacts["frac"])),
                },
            }
        )
        if not gaps:
            break
        if pass_index == max_passes - 1:
            break
        before = (
            context["depth"],
            len(context.get("cues") or {}),
            sum(1 for row in context["models"] if row.get("fields")),
        )
        deepen_context(context, gaps)
        after = (
            context["depth"],
            len(context.get("cues") or {}),
            sum(1 for row in context["models"] if row.get("fields")),
        )
        artifacts = render_artifacts(context)
        if after == before:
            passes.append(
                {
                    "pass": pass_index + 1,
                    "depth": context["depth"],
                    "gaps": assess_artifacts(artifacts, context),
                    "stats": passes[-1]["stats"],
                    "note": "no further evidence found",
                }
            )
            break
    final_gaps = assess_artifacts(artifacts, {**context, "depth": 99})
    if not context['routes'] and not context['models']:
        final_gaps.append({'code':'unsupported_inventory',
                          'message':'No supported first-party route or model inventory was found. This is not a complete application map.'})
    return {
        "project_root": str(root),
        "project_name": name,
        "routes": context["routes"],
        "models": context["models"],
        "cues": _observed_cues(context),
        "artifacts": artifacts,
        "passes": passes,
        "adequate": not final_gaps,
        "residual_gaps": final_gaps,
        "summary": {
            "route_count": len(context["routes"]),
            "model_count": len(context["models"]),
            "route_groups": sorted({row["group"] for row in context["routes"]}),
            "model_apps": sorted({row["app"] for row in context["models"]}),
            "cue_count": len(_observed_cues(context)),
            "widen": context.get("widen") or {},
            "passes": len(passes),
            "adequate": not final_gaps,
            "coverage": (
                'none' if not context['routes'] and not context['models']
                else 'complete' if (context.get('sitemap') or {}).get('coverage') in {'verified', 'inferred'}
                else 'partial'
            ),
            'python_http_route_count': python_routes['stats']['http_routes'],
            'python_page_count': python_routes['stats']['html_pages'],
            'sqlalchemy_model_count': model_inventory['sqlalchemy_model_count'],
            'model_diagram_omitted_count': max(0, len(model_inventory['models']) - 60),
            "limitations": _inventory_limitations(python_routes, model_inventory),
        },
    }


# ---------------------------------------------------------------------------
# HTML / views / URL sitemap cache.
# This is separate from scan_project(), which still builds plan artifacts.
# The sitemap never reads React routes or JS page modules.
# ---------------------------------------------------------------------------

_SITEMAP_VERSION = 5   # 5: default junk-page skip rules (cached v4 maps rebuild)
_SITEMAP_EDGE_KINDS = ("parent", "navigation", "journey", "auth", "redirect", "success", "failure")
_SITEMAP_STATUSES = ("verified", "inferred", "incomplete", "missing")
_MAX_SITEMAP_SOURCES = 2800
_MAX_SITEMAP_NODES = 200
_MAX_SITEMAP_EDGES = 800
_SITEMAP_READ_LIMIT = 400_000
_DEF_AT_COLUMN = re.compile(r"(?m)^(?:async\s+)?def\s+(\w+)\s*\(")
_CLASS_AT_COLUMN = re.compile(r"(?m)^class\s+(\w+)\s*(\([^)]*\))?\s*:")
_RENDER_TEMPLATE = re.compile(
    r"""(?:render|TemplateResponse)\(\s*[^,\n]+,\s*['\"]([^'\"]+\.html)['\"]"""
)
_TEMPLATE_ATTR = re.compile(r"""template_name\s*=\s*['\"]([^'\"]+\.html)['\"]""")
# A view that answers with data is an endpoint, not a page. Stencilling those is
# what fills the canvas with blank boxes.
_JSON_RESPONSE = re.compile(r"\bJsonResponse\b|\bJSONResponse\b|rest_framework\.responses\.Response")
# A Django page view names a template (or renders markup). A view that does
# neither answers with data, however it is spelled - a project-local
# api_response() helper is just as much an endpoint as JsonResponse.
_MARKUP_HINT = re.compile(r"\.html\b|<html|<body|<div|<form|<table|<section")
_REDIRECT_TARGET = re.compile(
    r"""(?:redirect|HttpResponseRedirect|HttpResponsePermanentRedirect)\(\s*(?:reverse\(\s*)?['\"]([^'\"]+)['\"]"""
)
_EXTENDS = re.compile(r"""\{%\s*extends\s+['\"]([^'\"]+)['\"]""")
_INCLUDE = re.compile(r"""\{%\s*include\s+['\"]([^'\"]+)['\"]""")
_URL_TAG = re.compile(r"""\{%\s*url\s+['\"]([^'\"]+)['\"]""")
_ANCHOR = re.compile(r"<a\b([^>]*)>(.*?)</a>", re.IGNORECASE | re.DOTALL)
_HREF = re.compile(r"""href\s*=\s*['\"]([^'\"#]+)['\"]""", re.IGNORECASE)
_AUTH_DECORATOR = re.compile(
    r"@(?:[\w\.]+\.)?(?:login_required|permission_required|user_passes_test|staff_member_required)\b"
)
_AUTH_MIXIN = re.compile(r"\b(?:LoginRequiredMixin|PermissionRequiredMixin|UserPassesTestMixin)\b")
_SCAFFOLD_NAME = re.compile(
    r"(?:^|/)(?:base|layout|skeleton|header|footer|nav|navbar|sidebar)(?:[._-][^/]+)?\.html$",
    re.IGNORECASE,
)
_ENDPOINT_VIEWS = re.compile(
    r"(?:^|\.)(?:RedirectView|redirect|robots_txt|serve_nocache_media)$",
    re.IGNORECASE,
)
_ENDPOINT_ROUTES = re.compile(
    r"(?:/robots\.txt|/sitemap\.xml|/media/|/static/|/favicon\.ico)(?:/|$)",
    re.IGNORECASE,
)


def _looks_like_endpoint(view_name: str, route: str) -> bool:
    if _ENDPOINT_VIEWS.search(str(view_name or "")):
        return True
    return bool(_ENDPOINT_ROUTES.search(str(route or "")))


def _limitation_affects_pages(row: dict[str, Any] | str) -> bool:
    """True when a discovery limitation is in a URL or view module that defines pages."""
    if isinstance(row, str):
        source = row
    else:
        source = str((row or {}).get("source") or "")
    lowered = source.replace("\\", "/").lower()
    if "management/commands" in lowered or "_backup" in lowered or "/backup/" in lowered:
        return False
    name = lowered.rsplit("/", 1)[-1]
    return name in {"urls.py", "views.py", "urls_i18n.py"} or name.startswith("urls_")


_JOURNEY_LABEL = re.compile(r"\b(?:continue|next|proceed|start|begin)\b", re.IGNORECASE)
_VALID_IF = re.compile(r"^if\b.*\bis_valid\b")
_LOGIN_NAMES = {"login", "signin", "sign_in", "log_in"}
_rebuild_guard = threading.Lock()
_rebuild_inflight: set[str] = set()


def _sitemap_slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-")
    return (slug or "node")[:48]


def _read_limited(path: Path) -> str:
    return _read_text_prefix(path, _SITEMAP_READ_LIMIT)


def iter_sitemap_sources(project_root: Path) -> list[Path]:
    """First-party Python and HTML sources. Never JS/JSX route tables or symlinks."""
    root = Path(project_root)
    found: list[Path] = []
    for path in _source_files(root):
        rel = path.relative_to(root)
        if path.suffix == '.py' or ('templates' in rel.parts and path.suffix == '.html'):
            found.append(path)
        if len(found) >= _MAX_SITEMAP_SOURCES:
            break
    return sorted(found, key=lambda item: item.relative_to(root).as_posix())


def _sitemap_fingerprint(project_root: Path) -> dict[str, dict[str, int]]:
    root = Path(project_root)
    fingerprint: dict[str, dict[str, int]] = {}
    for path in iter_sitemap_sources(root):
        try:
            stat = path.stat()
        except OSError:
            continue
        fingerprint[path.relative_to(root).as_posix()] = {"size": int(stat.st_size), "mtime_ns": int(stat.st_mtime_ns)}
    return fingerprint


def sitemap_cache_path(project_root: Path, cache_dir: Path | None = None) -> Path:
    root = Path(project_root).expanduser().resolve()
    digest = hashlib.sha256(str(root).encode("utf-8")).hexdigest()[:20]
    base = Path(cache_dir) if cache_dir else Path.home() / ".decisionsai" / "sitemap-cache"
    return base / f"{digest}.json"


def _normalize_route(raw: str) -> str:
    text = str(raw or "").strip().lstrip("^").rstrip("$")
    text = re.sub(r"\(\?P<(\w+)>[^)]+\)", r":\1", text)
    text = re.sub(r"<(?:\w+:)?(\w+)>", r":\1", text)
    text = text.replace("\\", "")
    if not text.startswith("/"):
        text = "/" + text
    text = re.sub(r"/{2,}", "/", text)
    if text != "/":
        text = text.rstrip("/") or "/"
    return text


def captured_for(captured: dict[str, Any], route: str, routes: Iterable[str] = ()) -> Any:
    """What was captured for ``route``: the exact path, else a concrete capture of a ``:param`` route
    (``/charters/12`` for ``/charters/:id``) that is not itself a declared route (``/charters/new``)."""
    norm = _normalize_route(route)
    if norm in captured:
        return captured[norm]
    if ":" not in norm:
        return None
    declared = {_normalize_route(other) for other in routes}
    for concrete in sorted(captured):
        if ":" not in concrete and concrete not in declared and _route_matches(norm, concrete):
            return captured[concrete]
    return None


def _route_matches(pattern: str, concrete: str) -> bool:
    left = [part for part in _normalize_route(pattern).split("/") if part]
    right = [part for part in _normalize_route(concrete).split("/") if part]
    if len(left) != len(right):
        return False
    for pattern_part, concrete_part in zip(left, right):
        if pattern_part.startswith(":"):
            continue
        if pattern_part != concrete_part:
            return False
    return True


def _ast_name(node) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _ast_string(node) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _django_view_name(node) -> str:
    if not isinstance(node, ast.Call):
        return _ast_name(node)
    name = _ast_name(node.func)
    if name == "as_view" and isinstance(node.func, ast.Attribute):
        return _ast_name(node.func.value)
    if name in {"is_logged_in", "login_required", "staff_member_required"} and node.args:
        return _django_view_name(node.args[0])
    return ""


def _parse_url_maps(files: list[Path], root: Path) -> list[dict[str, str]]:
    declarations = {}
    includes = {}
    for path in files:
        if path.name != "urls.py":
            continue
        try:
            tree = ast.parse(_read_limited(path))
        except (SyntaxError, ValueError):
            continue
        declarations[path] = []
        includes[path] = []
        for call in sorted((node for node in ast.walk(tree) if isinstance(node, ast.Call)), key=lambda node: node.lineno):
            if _ast_name(call.func) not in {"path", "re_path", "url"} or len(call.args) < 2:
                continue
            raw = _ast_string(call.args[0])
            target = call.args[1]
            if raw is None:
                continue
            route = _normalize_route(raw)
            if any(char in route for char in "[]()^$|*+?"):
                continue
            if isinstance(target, ast.Call) and _ast_name(target.func) == "include":
                module = _ast_string(target.args[0]) if target.args else None
                if module:
                    includes[path].append((route, module))
                continue
            view = _django_view_name(target)
            if not view or view in {"redirect", "serve"}:
                continue
            name = next((_ast_string(item.value) for item in call.keywords if item.arg == "name"), None)
            declarations[path].append((route, name or view, view))

    children = {}
    mounted = set()
    for path, entries in includes.items():
        children[path] = []
        for prefix, module in entries:
            parts = tuple(module.split("."))
            matches = [candidate for candidate in declarations if candidate.with_suffix("").parts[-len(parts):] == parts]
            if len(matches) == 1:
                child = matches[0]
                children[path].append((prefix, child))
                mounted.add(child)

    rows = {}

    def visit(path, prefix, ancestors):
        if path in ancestors or len(rows) >= _MAX_SITEMAP_NODES:
            return
        for route, name, view in declarations[path]:
            full_route = _normalize_route(prefix.rstrip("/") + route)
            if full_route.startswith(("/api", "/static")) or "/admin" in full_route:
                continue
            rows.setdefault((full_route, name), {"route": full_route, "url_name": name, "view": view,
                                                 "source": path.relative_to(root).as_posix()})
            if len(rows) >= _MAX_SITEMAP_NODES:
                return
        for mount, child in children[path]:
            visit(child, _normalize_route(prefix.rstrip("/") + mount), {*ancestors, path})

    for path in declarations:
        if path not in mounted:
            visit(path, "", set())
    return list(rows.values())


def _parse_views(files: list[Path], root: Path) -> dict[str, dict[str, Any]]:
    views: dict[str, dict[str, Any]] = {}
    for path in files:
        rel = path.relative_to(root)
        if path.name != "views.py" and not (path.parent.name == "views" and path.suffix == ".py"):
            continue
        text = _read_limited(path)
        spans: list[tuple[int, int, str, str]] = []
        marks = [(match.start(), match.end(), "def", match.group(1)) for match in _DEF_AT_COLUMN.finditer(text)]
        marks += [(match.start(), match.end(), "class", match.group(1)) for match in _CLASS_AT_COLUMN.finditer(text)]
        marks.sort()
        for index, (start, end, kind, name) in enumerate(marks):
            stop = marks[index + 1][0] if index + 1 < len(marks) else len(text)
            spans.append((start, stop, kind, name))
        for start, stop, kind, name in spans:
            if name.startswith("_"):
                continue
            header = text[max(0, start - 400):start]
            body = text[start:stop]
            decorators = _decorators(header)
            auth = any(_AUTH_DECORATOR.search(item) for item in decorators) or bool(_AUTH_MIXIN.search(body if kind == "class" else header))
            template = ""
            render_match = _RENDER_TEMPLATE.search(body)
            attr_match = _TEMPLATE_ATTR.search(body)
            if render_match:
                template = render_match.group(1).strip()
            elif attr_match:
                template = attr_match.group(1).strip()
            explicit = bool(template)
            success, failure, other = _split_outcome_regions(body)
            entry = views.get(name)
            if entry and entry.get("template"):
                continue
            views[name] = {
                "name": name,
                "kind": kind,
                "template": template,
                "explicit_template": explicit,
                # A page view names a template. A view that does not, and that
                # renders no markup, is an endpoint - whether it uses
                # JsonResponse or a project-local api_response() helper.
                "endpoint": bool(
                    not template
                    and (_JSON_RESPONSE.search(body) or not _MARKUP_HINT.search(body))
                ),
                "auth": auth,
                "success": _REDIRECT_TARGET.findall(success),
                "failure": _REDIRECT_TARGET.findall(failure),
                "redirects": _REDIRECT_TARGET.findall(other),
                "source": rel.as_posix(),
            }
    return views


def _decorators(header: str) -> list[str]:
    found: list[str] = []
    for line in reversed(header.splitlines()):
        stripped = line.strip()
        if not stripped:
            if found:
                break
            continue
        if stripped.startswith("@"):
            found.append(stripped)
            continue
        break
    return found


def _split_outcome_regions(body: str) -> tuple[str, str, str]:
    success: list[str] = []
    failure: list[str] = []
    other: list[str] = []
    mode = "other"
    base_indent: int | None = None
    for line in body.splitlines()[1:]:
        stripped = line.strip()
        indent = len(line) - len(line.lstrip(" "))
        if mode != "other" and base_indent is not None and stripped and indent <= base_indent and not re.match(r"(elif|else)\b", stripped):
            mode = "other"
            base_indent = None
        if _VALID_IF.match(stripped):
            mode = "success"
            base_indent = indent
            continue
        if mode == "success" and base_indent is not None and indent == base_indent and re.match(r"(elif|else)\b", stripped):
            mode = "failure"
            continue
        if mode == "failure" and base_indent is not None and stripped and indent <= base_indent and not re.match(r"(elif|else)\b", stripped):
            mode = "other"
            base_indent = None
        if mode == "success":
            success.append(line)
        elif mode == "failure":
            failure.append(line)
        else:
            other.append(line)
    return "\n".join(success), "\n".join(failure), "\n".join(other)


def _template_index(files: list[Path], root: Path) -> dict[str, dict[str, str]]:
    index: dict[str, dict[str, str]] = {}
    for path in files:
        rel = path.relative_to(root)
        if path.suffix != ".html" or "templates" not in rel.parts:
            continue
        parts = rel.parts
        marker = parts.index("templates")
        key = "/".join(parts[marker + 1:])
        if not key or key in index:
            continue
        text = _read_limited(path)
        extends = _EXTENDS.findall(text)
        index[key] = {
            "key": key,
            "path": rel.as_posix(),
            "text": text,
            "extends": extends[0] if extends else "",
            "includes": _INCLUDE.findall(text),
        }
    return index


def _resolve_template_key(name: str, index: dict[str, dict[str, str]]) -> str | None:
    cleaned = str(name or "").strip().lstrip("/")
    if not cleaned:
        return None
    if cleaned in index:
        return cleaned
    matches = [key for key in index if key.endswith("/" + cleaned)]
    if len(matches) == 1:
        return matches[0]
    return None


def _is_login_page(row: dict[str, str]) -> bool:
    return row["url_name"].lower() in _LOGIN_NAMES or row["route"].rstrip("/").endswith("/login") or row["route"] in {"/login", "/signin"}


def _unique_id(prefix: str, key: str, used: set[str]) -> str:
    base = f"{prefix}-{_sitemap_slug(key)}"
    candidate = base
    serial = 2
    while candidate in used:
        candidate = f"{base}-{serial}"
        serial += 1
    used.add(candidate)
    return candidate


def _add_edge(edges: list[dict[str, str]], seen: set[tuple[str, str, str]], source: str, target: str, kind: str, label: str = "") -> None:
    if not source or not target or source == target or kind not in _SITEMAP_EDGE_KINDS:
        return
    key = (source, target, kind)
    if key in seen or len(edges) >= _MAX_SITEMAP_EDGES:
        return
    seen.add(key)
    edges.append({"from": source, "to": target, "kind": kind, "label": label[:80]})


def _coverage(nodes: list[dict[str, Any]], template_count: int) -> tuple[str, str]:
    pages = [
        node for node in nodes
        if node.get("kind") == "page" and node.get("route")
        and not (str(node.get("route") or "").startswith("/admin") and not node.get("template"))
    ]
    if template_count == 0 and not pages:
        return (
            "missing",
            "No HTML templates found. Sitemap was not inferred from React routes or JavaScript page files.",
        )
    if template_count == 0:
        return (
            "incomplete",
            "No HTML templates found. URL and view names are recorded as incomplete or missing, not invented from React routes.",
        )
    if not pages:
        return ("incomplete", "Only scaffolding templates were found. No content page is wired to a view and URL.")
    statuses = {str(node.get("status")) for node in pages}
    if statuses & {"missing", "incomplete"}:
        missing = sum(1 for node in pages if node.get("status") in {"missing", "incomplete"})
        return ("incomplete", f"{missing} page(s) are missing a template, view, or URL.")
    if "inferred" in statuses:
        return ("inferred", "Some templates were inferred from the view name because the view did not name a template.")
    return ("verified", "")


def _stack_summary(root: Path) -> dict[str, Any]:
    try:
        from distr.core.planning import stack_detect

        return stack_detect.summary(stack_detect.detect_stacks(root))
    except Exception:
        logger.debug("scan: stack detection failed", exc_info=True)
        return {"stacks": [], "verdict": ""}


def build_html_sitemap(project_root: Path | str, *, _python_routes: dict | None = None) -> dict[str, Any]:
    """Build source-backed HTML pages, keeping JSON endpoints out of the sitemap."""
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
        endpoint_by_kind = bool(view and view.get("endpoint")) or _looks_like_endpoint(view_name, route_name)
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

    template_users: dict[str, list[int]] = {}
    for index, page in enumerate(pages):
        if page["template_found"]:
            template_users.setdefault(page["template"], []).append(index)

    nodes: list[dict[str, Any]] = []
    page_ids: dict[int, str] = {}
    template_node_ids: dict[str, str] = {}
    by_name: dict[str, str] = {}
    by_route: dict[str, str] = {}

    for index, page in enumerate(pages):
        if len(nodes) >= _MAX_SITEMAP_NODES:
            break
        node_id = _unique_id("page", page["url_name"] or page["route"], used_ids)
        page_ids[index] = node_id
        by_name.setdefault(page["url_name"], node_id)
        by_route.setdefault(page["route"], node_id)
        nodes.append(
            {
                "id": node_id,
                "kind": "page",
                "label": _title(page["url_name"] or page["route"].strip("/") or "home"),
                "route": page["route"],
                "template": page["template"],
                "view": page["view"],
                "url_name": page["url_name"],
                "status": page["status"] if page["status"] in _SITEMAP_STATUSES else "incomplete",
                "auth": page["auth"],
                'auth_known': page['view_meta'].get('auth_known', True),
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
        if len(users) < 2:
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
        if key in scaffold_templates or key in template_node_ids or key in template_users:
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
    routes = {page["route"] for page in pages}
    for index, page in enumerate(pages):
        parent = _parent_route(page["route"], routes)
        if parent and parent in by_route and index in page_ids:
            _add_edge(edges, edge_seen, by_route[parent], page_ids[index], "parent", parent)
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

    nodes = [node for node in nodes if node.get("kind") != "page" or node.get("route")]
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


def _parent_route(route: str, routes: set[str]) -> str | None:
    parts = [part for part in _normalize_route(route).split("/") if part and not part.startswith(":")]
    for length in range(len(parts) - 1, 0, -1):
        candidate = "/" + "/".join(parts[:length])
        if candidate in routes:
            return candidate
    return None


def _template_links(text: str) -> list[tuple[tuple[str, str], str]]:
    links: list[tuple[tuple[str, str], str]] = []
    seen: set[tuple[str, str]] = set()
    for attrs, inner in _ANCHOR.findall(text):
        label = _clean_cue_text(inner)
        url_match = _URL_TAG.search(attrs) or _URL_TAG.search(inner)
        href_match = _HREF.search(attrs)
        target: tuple[str, str] | None = None
        if url_match:
            target = ("name", url_match.group(1))
        elif href_match:
            href = href_match.group(1).split("?", 1)[0]
            if href.startswith("/") and not href.startswith("//"):
                target = ("path", href)
        if target:
            links.append((target, label))
            seen.add(target)
    for name in _URL_TAG.findall(text):
        target = ("name", name)
        if target not in seen:
            seen.add(target)
            links.append((target, name))
    return links


def _write_sitemap_cache(path: Path, project_root: Path, model: dict[str, Any], fingerprint: dict[str, dict[str, int]]) -> None:
    from distr.core.memory.files import atomic_write_text

    payload = {
        "version": _SITEMAP_VERSION,
        "project_root": str(project_root),
        "fingerprint": fingerprint,
        "built_at": datetime.now(timezone.utc).isoformat(),
        "model": model,
    }
    atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _read_sitemap_cache(path: Path, project_root: Path) -> dict[str, Any] | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeError):
        return None
    if (not isinstance(payload, dict) or payload.get("version") != _SITEMAP_VERSION
            or payload.get("project_root") != str(project_root)):
        return None
    model = payload.get("model")
    if (not isinstance(model, dict) or model.get('version') != _SITEMAP_VERSION
            or not isinstance(model.get('nodes'), list) or not isinstance(model.get('edges'), list)
            or not isinstance(model.get('scaffolding'), list)
            or model.get('coverage') not in {'missing', 'incomplete', 'inferred', 'verified'}):
        return None
    if any(not isinstance(node, dict) or not isinstance(node.get('id'), str)
           or node.get('kind') not in {'page', 'page_template'} or node.get('status') not in _SITEMAP_STATUSES
           for node in model['nodes']):
        return None
    if any(not isinstance(edge, dict) or not isinstance(edge.get('from'), str)
           or not isinstance(edge.get('to'), str) or edge.get('kind') not in _SITEMAP_EDGE_KINDS
           for edge in model['edges']):
        return None
    payload["model"] = model
    return payload


def rebuild_sitemap_cache(project_root: Path | str, cache_path: Path | None = None) -> dict[str, Any]:
    """Write the sitemap cache from the current HTML templates, views, and URL maps."""
    root = Path(project_root).expanduser().resolve()
    path = Path(cache_path) if cache_path else sitemap_cache_path(root)
    model = build_html_sitemap(root)
    model["built_at"] = datetime.now(timezone.utc).isoformat()
    _write_sitemap_cache(path, root, model, _sitemap_fingerprint(root))
    return model


def _schedule_sitemap_rebuild(project_root: Path, cache_path: Path) -> None:
    """Rebuild off the request path. Callers do not use the scan button."""
    key = str(cache_path)
    with _rebuild_guard:
        if key in _rebuild_inflight:
            return
        _rebuild_inflight.add(key)

    def run() -> None:
        try:
            rebuild_sitemap_cache(project_root, cache_path=cache_path)
        except OSError:
            return
        finally:
            with _rebuild_guard:
                _rebuild_inflight.discard(key)

    threading.Thread(target=run, name="sitemap-rebuild", daemon=True).start()


def ensure_sitemap_cache(project_root: Path | str, cache_path: Path | None = None) -> dict[str, Any]:
    """Return the cached sitemap, building it on first scan and scheduling a rebuild on drift."""
    root = Path(project_root).expanduser().resolve()
    path = Path(cache_path) if cache_path else sitemap_cache_path(root)
    fingerprint = _sitemap_fingerprint(root)
    cached = _read_sitemap_cache(path, root) if path.is_file() else None
    if cached is None:
        return rebuild_sitemap_cache(root, cache_path=path)
    if cached.get("fingerprint") == fingerprint:
        return cached["model"]
    _schedule_sitemap_rebuild(root, path)
    return cached["model"]




def scan_project(project_root: Path | str, *, project_name: str = "", max_passes: int = 4) -> dict[str, Any]:
    """Public entry used by Plan materialize — always runs the iterative builder."""
    return build_plan(project_root, project_name=project_name, max_passes=max_passes)


# ---------------------------------------------------------------------------
# N4 "widen": Rebuild Interfaces also uses the HTML sitemap (Django url maps + views + templates).
# Deterministic, bounded, read-only. Only field names / labels / types / button and heading text are taken
# from templates (via _extract_screen_cues, which never reads value= attributes); .env and dotfiles are never
# sitemap sources (iter_sitemap_sources); huge or binary templates are skipped.
_MAX_WIDEN_ROUTES = 40
_MAX_TEMPLATE_FIELDS = 6
_MAX_TEMPLATE_BYTES = 200_000


def _template_cue(text: str) -> dict[str, Any] | None:
    if not text or len(text) > _MAX_TEMPLATE_BYTES or "\x00" in text:
        return None
    cue = _extract_screen_cues(text)
    if not _cue_has_content(cue):
        return None
    cue["fields"] = cue["fields"][:_MAX_TEMPLATE_FIELDS]
    cue["types"] = {k: v for k, v in (cue.get("types") or {}).items() if k in cue["fields"]}
    cue["buttons"] = cue["buttons"][:3]
    cue["headings"] = cue["headings"][:6]
    cue["links"] = cue["links"][:4]
    return cue


def enrich_cues_from_dom(
    context: dict[str, Any],
    base_url: str,
    *,
    limit: int = 40,
    timeout_ms: int = 8000,
) -> int:
    """Fill cues from the rendered DOM, for pages source cannot describe.

    The i18n case: `Home.tsx` says `<h2>{copy.moreTitle}</h2>`, so a static
    extractor sees nothing and the strings only exist after the app resolves them.
    Only pages whose cue is thin are rendered - this is the expensive path.

    Never raises: no browser, no server, a slow page all mean no enrichment.
    """
    if not base_url:
        return 0
    try:
        from distr.core.planning import dom_cues

        if not dom_cues.available():
            return 0
        thin: list[str] = []
        for url, cue in (context.get("template_cues") or {}).items():
            if cue.get("observed"):
                continue
            if len(cue.get("fields") or []) + len(cue.get("headings") or []) >= 3:
                continue
            thin.append(url)
        thin.extend(
            str(row.get("url") or "")
            for row in (context.get("_routes") or [])
            if str(row.get("url") or "") and str(row.get("url")) not in (context.get("template_cues") or {})
        )
        wanted = [url for url in dict.fromkeys(thin) if url][:limit]
        if not wanted:
            return 0
        observed = dom_cues.read_routes(base_url, wanted, limit=limit, timeout_ms=timeout_ms)
        changed = 0
        for url, cue in observed.items():
            existing = (context.get("template_cues") or {}).get(url)
            if existing:
                context["template_cues"][url] = dom_cues.merge_into(existing, cue)
            else:
                context["template_cues"][url] = cue
            changed += 1
        if changed:
            logger.info("scan: enriched %d cue(s) from the rendered DOM", changed)
        return changed
    except Exception:
        logger.debug("scan: DOM enrichment skipped", exc_info=True)
        return 0


def _captured_page_cues(project_root: Path) -> dict[str, dict[str, Any]]:
    """Rendered-DOM cues saved beside page screenshots in planning/, keyed by route.

    The Interfaces map writes them when it captures a page (iface_shots). They
    describe pages whose markup the source scan cannot see, such as Django admin.
    """
    from urllib.parse import urlparse

    out: dict[str, dict[str, Any]] = {}
    for directory in (project_root / "planning", project_root / ".planning"):
        if not directory.is_dir() or directory.is_symlink():
            continue
        for meta in sorted(directory.glob("*.json")):
            try:
                data = json.loads(meta.read_text(encoding="utf-8"))
            except (OSError, ValueError, UnicodeError):
                continue
            if not isinstance(data, dict) or not isinstance(data.get("cues"), dict) or not data.get("url"):
                continue
            route = _normalize_route(urlparse(str(data["url"])).path or "/")
            if _cue_has_content(data["cues"]):
                from distr.core.planning.dom_cues import clean_cue
                out.setdefault(route, clean_cue(data["cues"]))
    return out


def _captured_page_layouts(project_root: Path) -> dict[str, dict[str, list[str]]]:
    """Stencil layouts (DSL lines per node budget) saved beside page screenshots, keyed by route."""
    from urllib.parse import urlparse

    from distr.core.planning.layout_probe import sanitize_lines

    out: dict[str, dict[str, list[str]]] = {}
    for directory in (project_root / "planning", project_root / ".planning"):
        if not directory.is_dir() or directory.is_symlink():
            continue
        for meta in sorted(directory.glob("*.json")):
            try:
                data = json.loads(meta.read_text(encoding="utf-8"))
            except (OSError, ValueError, UnicodeError):
                continue
            if not isinstance(data, dict) or not isinstance(data.get("layouts"), dict) or not data.get("url"):
                continue
            tiers = {str(k): lines for k, v in data["layouts"].items() if str(k).isdigit() and (lines := sanitize_lines(v))}
            if tiers:
                out.setdefault(_normalize_route(urlparse(str(data["url"])).path or "/"), tiers)
    return out


def _flow_and_base_screens(root: Path, project_name: str) -> list[list[str]]:
    """The flow map and base-template stencil, from what the capture browser saw. Empty until pages are captured."""
    try:
        from distr.core.planning import base_style, flow_map

        pages = flow_map.captured_pages(root)
        if not pages:
            return []
        return [flow_map.wire_lines(pages, project_name), base_style.stencil_lines(flow_map.project_style(pages), project_name)]
    except Exception:
        logger.debug("scan: flow map not built", exc_info=True)
        return []


def _layout_screen_lines(
    row: dict[str, str],
    tier_lines: list[str],
    *,
    models: list[dict[str, Any]],
    fr_id: str | None,
) -> list[str]:
    """A route's captured layout as wire lines, with the same bindings the schematic stencil carries."""
    title = _quote(row["title"])
    route = _wire_route(row["url"])
    head_tail = tier_lines[0].split(" layout=v2", 1)[1]
    screen = [f'screen "{title}" device=desktop' + (f' route="{_quote(route)}"' if route else "") + " layout=v2" + head_tail]
    first_button = True
    for line in tier_lines[1:]:
        match = re.match(r'^(\s*)(input|select|textarea) "((?:[^"\\]|\\.)*)"', line)
        if match:
            bind = _bind_field(match.group(3).replace('\\"', '"'), models, route_name=row["name"])
            if bind:
                line += f" bind={bind}"
        elif first_button and re.match(r'^\s*button "', line):
            first_button = False
            line += " variant=primary" + (f" requirement={fr_id}" if fr_id else "")
        screen.append(line)
    return screen


def _apply_captured_cues(root: Path, context: dict[str, Any]) -> int:
    """Use a captured page's cues only for a route the source left empty."""
    captured = _captured_page_cues(root)
    if not captured:
        return 0
    template_cues = context.setdefault("template_cues", {})
    applied = 0
    for row in context.get("routes") or []:
        url = str(row.get("url") or "")
        cue = captured_for(captured, url, (r.get("url") or "" for r in context.get("routes") or [])) if url else None
        if not cue:
            continue
        existing = template_cues.get(url)
        if existing and _cue_has_content(existing):
            continue
        template_cues[url] = {**cue, "observed": True}
        applied += 1
    return applied


def widen_routes_with_sitemap(root: Path, routes: list[dict[str, str]], context: dict[str, Any]) -> dict[str, int]:
    """Union sitemap pages into `routes` (dedupe on the normalised URL) and collect template form cues into
    context["template_cues"] keyed by the route URL used in the wire output. Mutates routes/context."""
    stats = {"sitemap_pages": 0, "routes_added": 0, "template_cues": 0}
    context.setdefault("template_cues", {})
    try:
        files = iter_sitemap_sources(root) if root.is_dir() else []
        sitemap = build_html_sitemap(root, _python_routes=context.get('_python_routes'))
        context['sitemap'] = sitemap
        templates = _template_index(files, root)
    except Exception:  # noqa: BLE001 - widening is best effort; the plain route scan still works
        return stats
    for row in routes:
        if "url" not in row:
            row["url"] = str(row.get("route") or row.get("path") or "")
    by_norm = {_normalize_route(row["url"]): row for row in routes if row.get("url")}
    # React cues placed above; a Python template for the same route still counts.
    react_cues: dict[str, dict[str, Any]] = {}
    # If the project's pages live in another stack, stencil from there. Tensology's
    # Django side is an API; its pages are 57 React components.
    try:
        from distr.core.planning import stack_detect

        page_stack = stack_detect.page_stack(root)
        if page_stack and page_stack.name in ("react", "vue", "svelte"):
            app_root = Path(page_stack.root)
            existing = {_normalize_route(row["url"]) for row in routes if row.get("url")}
            for row in scan_react_pages(app_root):
                norm = _normalize_route(row["url"])
                cue = row.pop("cue", None)
                if norm not in existing and len(routes) < _MAX_WIDEN_ROUTES:
                    routes.append(row)
                    existing.add(norm)
                    stats["routes_added"] += 1
                if cue and _cue_has_content(cue) and norm not in context["template_cues"]:
                    context["template_cues"][norm] = cue
                    react_cues[norm] = cue
                    stats["template_cues"] += 1
    except Exception:
        logger.debug("scan: react page widening skipped", exc_info=True)

    for node in sitemap.get("nodes") or []:
        if node.get("kind") != "page" or not node.get("route"):
            continue
        stats["sitemap_pages"] += 1
        norm = _normalize_route(node["route"])
        row = by_norm.get(norm)
        if row is None and stats["routes_added"] < _MAX_WIDEN_ROUTES and len(routes) < 80:
            name = str(node.get("url_name") or norm.strip("/").replace("/", "_").replace(":", "") or "home")
            row = {"url": norm, "name": name, "view": str(node.get("view") or ""), "title": str(node.get("label") or _title(name)),
                   "group": _group_for_route(norm, name), "source": "sitemap"}
            routes.append(row)
            by_norm[norm] = row
            stats["routes_added"] += 1
        if row is None:
            continue
        key = _resolve_template_key(str(node.get("template") or ""), templates) if node.get("template") else None
        cue = _compose_template_cue(key, templates) if key else None
        if not cue:
            continue
        cue["path"] = templates[key]["path"]
        react = react_cues.pop(row["url"], None)
        if react is not None:
            # Template first, then the React page at the same route: both are source evidence.
            _merge_cues(cue, react)
            context["template_cues"][row["url"]] = cue
        elif row["url"] not in context["template_cues"]:
            context["template_cues"][row["url"]] = cue
            stats["template_cues"] += 1
    return stats


MAX_EXTENDS_DEPTH = 5


def _compose_template_cue(key: str, templates: dict[str, dict[str, str]]) -> dict[str, Any] | None:
    """A page's cue from its whole inheritance chain: base shell, then the page.

    A page is a composition - `{% extends "base.html" %}` plus its blocks - so the
    shell (header, nav, footer) and the page's own fields both belong in the
    stencil. Reading only the page's own template is why stencils render without a
    nav or a footer.
    """
    chain: list[str] = []
    seen: set[str] = set()
    current = key
    while current and current not in seen and len(chain) < MAX_EXTENDS_DEPTH:
        seen.add(current)
        chain.append(current)
        parent = templates.get(current, {}).get("extends") or ""
        current = _resolve_template_key(parent, templates) if parent else None

    composed: dict[str, Any] | None = None
    # Outermost base first, so the page's own content wins on merge.
    for item_key in reversed(chain):
        text = templates.get(item_key, {}).get("text") or ""
        cue = _template_cue(text)
        if not cue:
            continue
        if composed is None:
            composed = cue
        else:
            _merge_cues(composed, cue)
    return composed
