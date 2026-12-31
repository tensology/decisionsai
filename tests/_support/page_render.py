"""Deterministic dry-run page render.

The stencil (layout DSL) says where things go; the base template, project theme and captured base
style say how they look. This renders the stencil directly to static HTML - the same structure and
tokens wireframe.js renders in the browser - with no model call and no runtime dependency. It never
writes into a project: ``render_page`` refuses an output folder inside any project's folder.
"""
from __future__ import annotations

import html as _html
import json
import logging
import re
from pathlib import Path
from typing import Any

from distr.core.planning import base_style, base_template, project_theme

logger = logging.getLogger(__name__)

MAX_HTML = 400_000
MAX_STENCIL_CHARS = 26_000

DSL_GUIDE = """Reading the stencil (Decisions layout DSL, indentation = nesting):
- Types: stack/section/main/header/nav/footer/sidebar/form/list/item/card/dialog/hero/box are containers; row = flex row; grid = CSS grid; text/heading/link/button/input/select/textarea/checkbox/radio/image/divider are leaves.
- flow=col|row|grid|block sets the container's layout; columns=N is N equal grid columns; tracks="a,b,c" lists grid tracks (px, %, fr, auto); gap/rgap/cgap are gaps in px; wrap=true wraps; justify=start|center|end|between|around|evenly; align=start|center|end|stretch|baseline.
- w=px|N%|fill is the element's width (fill = 100%); grow=N is flex-grow (flex: N 1 0%); maxw/minh are max-width/min-height in px; h is height in px; ratio=W/H is the aspect ratio of an image box; span=N spans N grid columns.
- mar="t r b l" and pad="t r b l" are px (mar may use auto: centring); pos=abs|fixed|sticky with top/left in px; fill=white|light|mid|dark|accent|image is a surface (map to the base template's colours: white = page surface, light/mid = panels, dark = footers/dark bars, accent = brand/button colour, image = a photo); line=trbl are borders on those sides; radius is px; shadow=true is a soft shadow.
- Text leaves: the quoted label is the real text. tw=N is the text's width as % of the box, lines=N is the line count, fs=px font size and lh=px line height (6-200), fw=integer font weight (1-1000), ta=center|right, tone=muted|light (light = text on a dark fill). An explicit fw takes precedence over the legacy bold=true shorthand.
- rep=N means this element repeats N times (identical siblings): render N copies with plausible different content.
- at768="key:value;..." overrides those keys on screens 768px wide or narrower; "key:-" removes that key there. show=desktop hides the element at <=768px; show=mobile hides it above 768px; show=auth|guest: signed-in or signed-out only (show the guest version).
- approx=true marks a box that stands for deeper content the stencil did not expand; clip=true means overflow hidden (a scrolled window onto longer content).
- route= on links/buttons is where they go: use it as the href. `bind=`, `variant=`, `requirement=` are annotations.
The stencil's page is drawn 1440px wide on desktop."""

SYSTEM = (
    "DecisionsAI deterministic page renderer. The stencil's layout is rendered directly with the base "
    "template, project theme and captured base style; no model call is made."
)

_CONTAINERS = set("screen template slot content main nav sidebar header hero footer section stack row grid card form list item table menu tabs tab modal dialog alert toast draglist box".split())
_LEAVES = set("field input textarea select dropdown option checkbox radio toggle slider date calendar button link column badge avatar image divider spacer chart progress text heading".split())
_TRANSPARENT = set("screen template slot content main nav sidebar header hero footer section stack row grid card list item table menu tabs tab modal dialog alert toast draglist form box".split())
_FILLS = {"none": "transparent", "white": "var(--wf-color-surface)", "light": "var(--wf-color-background)",
          "mid": "var(--wf-color-line)", "dark": "var(--wf-color-ink)", "accent": "var(--wf-color-accent)",
          "image": "var(--wf-color-background)"}
_TEXT_LEAVES = ("text", "heading", "link")
_LAYOUT_KEYS = set("w h grow span maxw minh ratio mar pad flow columns tracks gap rgap cgap wrap justify align self pos top right bottom left z fill line radius shadow lines tw fs lh fw bold ta tone approx clip rep items show change".split())
_LAYOUT_ENUM = {
    "flow": {"block", "col", "row", "grid"}, "justify": {"start", "center", "end", "between", "around", "evenly"},
    "align": {"start", "center", "end", "stretch", "baseline"}, "self": {"start", "center", "end", "stretch", "baseline"},
    "pos": {"static", "abs", "fixed", "sticky"}, "fill": set(_FILLS), "ta": {"left", "center", "right"},
    "tone": {"dark", "muted", "light"}, "show": {"any", "auth", "guest", "desktop", "mobile"},
    "change": {"existing", "add", "edit", "remove"},
}
_LAYOUT_LEN = re.compile(r"^-?\d{1,5}(?:\.\d{1,2})?$")
_LAYOUT_PCT = re.compile(r"^\d{1,3}(?:\.\d{1,2})?%$")
_LAYOUT_VH = re.compile(r"^\d{1,3}d?vh$")
_LAYOUT_TRACK = re.compile(r"^(?:\d{1,2}(?:\.\d{1,2})?fr|\d{1,5}(?:\.\d{1,2})?(?:px|%)?|auto)$")
_SAFE_CSS = re.compile(r"^[#A-Za-z0-9 .,%()/\-]+$")
_TAGS = {"form": "div", "nav": "nav", "main": "main", "sidebar": "aside", "header": "header", "footer": "footer"}
_JUSTIFY = {"start": "flex-start", "center": "center", "end": "flex-end", "between": "space-between",
            "around": "space-around", "evenly": "space-evenly"}
_ALIGN = {"start": "flex-start", "center": "center", "end": "flex-end", "stretch": "stretch", "baseline": "baseline"}
_ATTRS = set("id label width height gap padding bind binding erd state template_lock requirement project_shell disabled w h grow span maxw minh ratio mar pad flow columns tracks rgap cgap wrap justify align self pos top right bottom left z fill line radius shadow lines tw fs lh fw bold ta tone approx clip rep items show at768 change spec route href active variant primary type name value placeholder required min max step rows options action method open alt src asset initials source kind method title note breakpoint device layer layout vw ph bg uses".split())
_BAD_URL = re.compile(r"[\x00-\x1f\x7f]")
_LOCAL_URL = re.compile(r"^(?:#[^\s\\]*|\/(?!\/)[^\s\\]*)$")
_HEX = re.compile(r"^#[\da-f]{6}$", re.I)
_FONT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _-]{0,59}$")
_CSP = ("<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'; "
        "img-src 'none'; font-src data:; connect-src 'none'; form-action 'none'; base-uri 'none'\">")
_LAYOUT_NODE_LIMIT = 4000
_LAYOUT_EXPANDED_LIMIT = 10000
_LAYOUT_DEPTH_LIMIT = 64


def forbidden_roots() -> list[Path]:
    """Every project folder: a dry-run render may never write inside one."""
    roots: list[Path] = []
    try:
        from distr.core.db import get_session
        from distr.core.db.projects import Project

        with get_session() as session:
            for project in session.query(Project).all():
                folder = str(getattr(project, "folder_location", "") or "").strip()
                if folder:
                    roots.append(Path(folder).expanduser().resolve())
    except Exception:
        logger.debug("page_render: project folders not listed", exc_info=True)
    return roots


def check_output_dir(out_dir: Path | str, extra_forbidden: list[Path] | None = None) -> Path:
    target = Path(out_dir).expanduser().resolve()
    for root in [*forbidden_roots(), *(extra_forbidden or [])]:
        if target == root or root in target.parents:
            raise ValueError(f"Dry-run output must not be inside a project folder ({root.name}).")
    target.mkdir(parents=True, exist_ok=True)
    return target


def pick_tier(layouts: dict[str, list[str]], limit: int = MAX_STENCIL_CHARS) -> list[str]:
    """The richest stored stencil that fits the prompt."""
    for tier in sorted(layouts, key=int, reverse=True):
        if len("\n".join(layouts[tier])) <= limit:
            return layouts[tier]
    smallest = layouts[min(layouts, key=int)] if layouts else []
    return smallest


def build_messages(*, route: str, stencil: list[str], style: dict[str, Any], controls: dict[str, Any] | None) -> list[dict[str, str]]:
    css = base_style.to_css(style) or "(no base template captured)"
    tokens = base_style.tokens(style)
    contracts = base_style.contracts(style)
    controls_md = flow_map_controls(route, controls) if controls else ""
    user = "\n\n".join([
        f"Page route: {route}",
        DSL_GUIDE,
        "BASE TEMPLATE CSS (use these values):\n```css\n" + css[:4000] + "\n```",
        "Base tokens: " + json.dumps(tokens, sort_keys=True)[:1500] + "\nForm conventions: " + json.dumps(contracts, sort_keys=True),
        "PAGE CONTROLS:\n" + (controls_md[:7000] or "(none recorded)"),
        "LAYOUT STENCIL:\n```\n" + "\n".join(stencil)[:MAX_STENCIL_CHARS] + "\n```",
        "Render deterministically with the base template and project theme.",
    ])
    return [{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}]


def flow_map_controls(route: str, controls: dict[str, Any]) -> str:
    try:
        from distr.core.planning import flow_map
        return flow_map.controls_markdown(route, controls, None)
    except Exception:
        return json.dumps(controls, sort_keys=True)[:7000]


_BAD_ATTR = re.compile(r"""\s(?:on\w+|srcset)\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)""", re.I)
_EXTERNAL = re.compile(r"""(?:src|data|poster|action)\s*=\s*(["'])\s*(?:https?:)?//[^"']*\1""", re.I)


def sanitise_html(html: str) -> str:
    """Static markup only: no scripts, handlers, remote resources or imports."""
    html = re.sub(r"<script\b.*?</script\s*>", "", html, flags=re.S | re.I)
    html = re.sub(r"<(?:link|iframe|object|embed|base|meta\s+http-equiv)\b[^>]*>", "", html, flags=re.I)
    html = _BAD_ATTR.sub("", html)
    html = _EXTERNAL.sub("", html)
    html = re.sub(r"@import[^;]+;", "", html, flags=re.I)
    html = re.sub(r"url\(\s*['\"]?\s*(?:https?:)?//[^)]*\)", "none", html, flags=re.I)
    html = re.sub(r"javascript:", "#", html, flags=re.I)
    return html[:MAX_HTML]


def parse_reply(text: str) -> str:
    text = (text or "").strip()
    text = re.sub(r"^```(?:json|html)?\s*|\s*```$", "", text)
    try:
        data = json.loads(text)
        html = data.get("html") if isinstance(data, dict) else ""
    except ValueError:
        match = re.search(r"<!doctype html.*</html\s*>", text, flags=re.S | re.I)
        html = match.group(0) if match else ""
    if not isinstance(html, str) or "<" not in html:
        raise ValueError("The model did not return an HTML document.")
    return sanitise_html(html)


# ---------------------------------------------------------------- deterministic stencil renderer

def _esc(value: Any) -> str:
    return _html.escape(str(value if value is not None else ""), quote=True)


def _attr(value: Any) -> str:
    return re.sub(r"[\x00-\x08\x0b\x1f\x7f]", "", str(value if value is not None else "")).replace('"', "&quot;")


def _tokenize(text: str) -> list[tuple[str, bool]]:
    tokens: list[tuple[str, bool]] = []
    token, quote, started, quoted, closed = "", "", False, False, False
    i = 0
    while i < len(text):
        c = text[i]
        if quote:
            if c == "\\":
                i += 1
                if i < len(text):
                    token += text[i]
            elif c == quote:
                quote, closed = "", True
            else:
                token += c
        elif c.isspace():
            if started:
                tokens.append((token, quoted))
            token, started, quoted, closed = "", False, False, False
        elif closed:
            closed = False
            tokens.append((token, quoted))
            token, started, quoted = "", True, False
            if c in "\"'":
                quote, quoted = c, True
            else:
                token += c
        elif c in "\"'":
            # A quote that starts a token marks a quoted label; a quote after
            # key= is an attribute value (key="value").
            if not started:
                quoted = True
            quote, started = c, True
        else:
            token += c
            started = True
        i += 1
    if started:
        tokens.append((token, quoted))
    return tokens


def _safe_url(value: str) -> str:
    text = str(value or "").strip()
    return text if _LOCAL_URL.match(text) and not _BAD_URL.search(text) else "#"


def _parse_attrs(text: str) -> tuple[str, str, dict[str, str]]:
    toks = _tokenize(text)
    if not toks:
        return "", "", {}
    kind = toks[0][0]
    label, attrs = "", {}
    for key, quoted in toks[1:]:
        if not quoted and "=" in key and not key.startswith("="):
            name, value = key.split("=", 1)
            if name and re.match(r"^[A-Za-z][\w-]*$", name):
                attrs[name] = value
                continue
        if not label:
            label = key
    return kind, label, attrs


def _parse_roots(source: str | list[str]) -> list[dict[str, Any]]:
    text = "\n".join(source) if isinstance(source, (list, tuple)) else str(source or "")
    lines = text.splitlines()[:4000]
    roots: list[dict[str, Any]] = []
    stack: list[tuple[int, dict[str, Any]]] = []
    for number, raw in enumerate(lines, start=1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if len(raw) > 200_000:
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        body = raw.strip()
        kind, label, attrs = _parse_attrs(body)
        if not kind or not re.match(r"^[A-Za-z][\w-]*$", kind):
            continue
        node = {"type": kind, "label": label, "attrs": _validated_attrs(attrs), "children": [], "line": number}
        while stack and stack[-1][0] >= indent:
            stack.pop()
        if stack:
            stack[-1][1]["children"].append(node)
        else:
            roots.append(node)
        stack.append((indent, node))
    return roots


def parse_stencil(source: str | list[str], page_id: str | None = None) -> dict[str, Any] | None:
    """Parse the indentation DSL into a deterministic tree (the named or first screen)."""
    roots = _parse_roots(source)
    screens = [node for node in roots if node["type"] == "screen"]
    chosen = next((node for node in screens if page_id and (node["attrs"].get("id") == page_id or node["label"] == page_id)), None)
    if chosen is None:
        chosen = screens[0] if screens else (roots[0] if roots else None)
    return chosen


def _length_ok(value: str, *, fill: bool = False, negative: bool = False, percent: bool = True, vh: bool = False) -> bool:
    if fill and value == "fill":
        return True
    if vh and _LAYOUT_VH.match(value):
        return int(re.sub(r"d?vh$", "", value)) <= 300
    if _LAYOUT_LEN.match(value):
        return (negative or not value.startswith("-")) and abs(float(value)) <= 20000
    return bool(percent and _LAYOUT_PCT.match(value) and float(value[:-1]) <= 100)


def _spacing_ok(value: str, allow_auto: bool) -> bool:
    parts = value.split(" ")
    return 1 <= len(parts) <= 4 and all(
        (allow_auto and part == "auto") or (re.match(r"^-?\d{1,4}(?:\.\d)?$", part) and (allow_auto or not part.startswith("-")))
        for part in parts)


def _layout_value_error(key: str, value: str) -> bool:
    """Mirror wireframe.js layoutValueError: True when the value is not safe for CSS."""
    if key == "w":
        return not _length_ok(value, fill=True)
    if key in ("h", "minh"):
        return not _length_ok(value, vh=True)
    if key == "maxw":
        return not _length_ok(value)
    if key in ("top", "right", "bottom", "left"):
        return not _length_ok(value, negative=True, percent=False)
    if key == "z":
        return not (re.match(r"^-?\d{1,4}$", value) and -10 <= int(value) <= 9999)
    if key in ("spec", "items"):
        return len(value) > 600 or bool(re.search(r"[\u0000-\u001f\u007f]", value))
    if key == "grow":
        return not re.match(r"^\d{1,2}(?:\.\d{1,2})?$", value)
    if key == "span":
        return not re.match(r"^(?:[1-9]|1[0-2])$", value)
    if key == "ratio":
        return not (re.match(r"^\d{1,2}(?:\.\d{1,3})?$", value) and 0.05 <= float(value) <= 50)
    if key == "mar":
        return not _spacing_ok(value, True)
    if key == "pad":
        return not _spacing_ok(value, False)
    if key == "columns":
        return not re.match(r"^(?:[1-9]|1[0-2])$", value)
    if key == "tracks":
        parts = value.split(",")
        return not (1 <= len(parts) <= 12 and all(_LAYOUT_TRACK.match(part) for part in parts))
    if key in ("rgap", "cgap", "gap"):
        return not (re.match(r"^\d{1,3}(?:\.\d)?$", value) and float(value) <= 400)
    if key == "radius":
        return not re.match(r"^\d{1,2}$", value)
    if key == "lines":
        return not re.match(r"^(?:[1-9]|[1-5]\d|60)$", value)
    if key == "tw":
        return not (re.match(r"^\d{1,3}(?:\.\d)?$", value) and 1 <= float(value) <= 100)
    if key in ("fs", "lh"):
        return not (re.match(r"^\d{1,3}$", value) and 6 <= int(value) <= 200)
    if key == "fw":
        return not re.match(r"^(?:[1-9]\d{0,2}|1000)$", value)
    if key == "rep":
        return not (re.match(r"^[1-9]\d{0,2}$", value) and int(value) <= 200)
    if key == "line":
        return not re.match(r"^(?!.*(.).*\1)[trbl]{1,4}$", value)
    if key in ("wrap", "shadow", "bold", "approx", "clip"):
        return value not in ("true", "false")
    return value not in _LAYOUT_ENUM.get(key, set())


def _validated_attrs(attrs: dict[str, str]) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in attrs.items():
        if key not in _LAYOUT_KEYS or not _layout_value_error(key, str(value)):
            out[key] = value
    return out


def _parse_overrides(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for part in str(text or "").split(";"):
        if ":" in part:
            key, value = part.split(":", 1)
            key, value = key.strip(), value.strip()
            if key in _ATTRS and key not in {"at768", "rep", "show", "approx"} and value:
                if value == "-" or not _layout_value_error(key, value):
                    out[key] = value
    return out


def _num(props: dict[str, Any], key: str, default: float = 0) -> float:
    try:
        return float(props.get(key, default))
    except (TypeError, ValueError):
        return default


def _len_css(value: Any) -> str:
    text = str(value)
    if text == "fill":
        return "100%"
    if text.endswith(("%", "vh")) or text.endswith("dvh"):
        return text
    return f"{text}px"


def _space_css(value: Any) -> str:
    return " ".join("auto" if part == "auto" else f"{part}px" for part in str(value).split())


def _theme_css(stencil_base: dict[str, Any] | None) -> tuple[str, str]:
    if not isinstance(stencil_base, dict):
        return "", ""
    theme = stencil_base.get("theme")
    if not isinstance(theme, dict):
        return "", ""
    font, display = theme.get("font"), theme.get("displayFont")
    if not (isinstance(font, str) and _FONT.fullmatch(font) and isinstance(display, str) and _FONT.fullmatch(display)):
        return "", ""
    keys = ("background", "surface", "ink", "muted", "line", "accent", "accentInk", "header", "headerInk", "footer", "footerInk")
    if not all(isinstance(theme.get(key), str) and _HEX.fullmatch(theme[key]) for key in keys):
        return "", ""
    faces = []
    for face in stencil_base.get("fonts") or []:
        if not isinstance(face, dict):
            continue
        if face.get("family") not in {font, display} or face.get("weight") not in (400, 500, 600, 700):
            continue
        url = str(face.get("url") or "")
        if re.match(r"^data:font/(?:woff2?|otf|ttf);base64,[A-Za-z0-9+/]+=*$", url):
            faces.append(f'@font-face{{font-family:"{face["family"]}";font-weight:{face["weight"]};src:url("{url}");font-display:swap}}')
    variables = ";".join(f"--stencil-{key}:{theme[key]}" for key in keys)
    css = "".join(faces) + (
        f"body.stencil-themed{{{variables};background:var(--stencil-background);color:var(--stencil-ink);font-family:\"{font}\",system-ui,sans-serif}}"
        f".stencil-themed .canvas{{background:var(--stencil-background)!important;border-color:var(--stencil-line)}}"
        f".stencil-themed .node:not(.plain):not([data-wf-fill]){{background:var(--stencil-surface);border-color:var(--stencil-line)}}"
        f".stencil-themed :is(input,select,textarea,button){{background:var(--stencil-surface);border-color:var(--stencil-line)}}"
        f".stencil-themed :is(.card,.dialog,.modal,.hero):not([data-wf-fill]){{background:var(--stencil-surface)!important}}"
        f".stencil-themed :is(.heading,.header>.label,.hero>.label,[data-type=heading]){{font-family:\"{display}\",system-ui,sans-serif}}"
        ".stencil-themed :is(.button[data-wf-variant=primary],.button[data-wf-primary=true]) :is(button,.button-link)"
        "{background:var(--stencil-accent);color:var(--stencil-accentInk);border-color:var(--stencil-accent)}"
        ".stencil-themed :is(header,footer)[data-project-shell]{position:relative;display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px 20px;padding:14px 18px;margin:0;outline:0;border-radius:0}"
        ".stencil-themed header[data-project-shell]{background:var(--stencil-header)!important;color:var(--stencil-headerInk)}"
        ".stencil-themed footer[data-project-shell]{background:var(--stencil-footer)!important;color:var(--stencil-footerInk)}"
        ".stencil-themed [data-project-shell] :is(.label,nav,a){color:inherit}"
        ".stencil-themed [data-project-shell] nav{display:flex;flex-wrap:wrap;gap:4px 12px;font-size:14px;width:auto!important;max-width:100%;margin:0!important}"
        ".stencil-themed [data-project-shell] nav>.node{width:auto!important;margin:0}"
        ".stencil-themed [data-project-shell] :is(a,.nav a){padding:5px 4px;color:inherit}"
        ".stencil-themed [data-project-shell]>.label{font-size:18px;line-height:24px;font-weight:700;margin:0}"
        ".stencil-themed header[data-type=header]:not(main header){background:var(--stencil-header);color:var(--stencil-headerInk)}"
        ".stencil-themed footer[data-type=footer]:not(main footer){background:var(--stencil-footer);color:var(--stencil-footerInk)}"
    )
    return css, "stencil-themed"


def _base_css(style: dict[str, Any] | None, project_folder: str | Path | None, stencil_base: dict[str, Any] | None) -> tuple[base_template.BaseTemplate, str]:
    tokens: dict[str, Any] = {}
    if isinstance(style, dict) and isinstance(style.get("tokens"), dict):
        tokens.update(style["tokens"])
    try:
        tokens.update(base_style.tokens(style or {}))
    except Exception:
        logger.debug("page_render: base style tokens unavailable", exc_info=True)
    base_name = str((stencil_base or {}).get("name") or "") if isinstance(stencil_base, dict) else ""
    if project_folder:
        try:
            derived = project_theme.derive_base_template(project_folder) or {}
            if isinstance(derived, dict):
                base_name = str(derived.get("name") or base_name)
                config = derived.get("config") if isinstance(derived, dict) else {}
                if isinstance(config, dict) and isinstance(config.get("tokens"), dict):
                    tokens.update(config["tokens"])
        except Exception:
            logger.debug("page_render: project theme unavailable", exc_info=True)
    base = base_template.parse_base({"tokens": {k: v for k, v in tokens.items() if v not in (None, "")}},
                                    name=base_name or "default-base")
    return base, base_template.to_css(base)


_CORE_CSS = """
:root{color-scheme:light}
*{box-sizing:border-box}
html,body{margin:0;padding:0}
body{background:var(--wf-color-background);color:var(--wf-color-ink);font:14px/20px var(--wf-font-family);-webkit-font-smoothing:antialiased}
.sheet{width:100%;max-width:var(--page-width);margin-inline:auto;padding:32px;background:var(--wf-color-background)}
.canvas{position:relative;width:100%;min-height:100%;background:var(--wf-color-surface);border:1px solid var(--wf-color-line);border-radius:14px;overflow:hidden}
.node{position:relative;min-width:0;box-sizing:border-box}
.node:not(.plain){background:var(--wf-color-surface)}
.label{display:block;overflow-wrap:anywhere;color:var(--wf-color-muted);font-size:var(--wf-font-size-1)}
.heading>.label,.header>.label,.hero>.label{font-size:var(--wf-font-size-5);font-weight:var(--wf-font-weight-strong);color:var(--wf-color-ink)}
.text{color:var(--wf-color-ink)}
input,textarea,select,button,progress{font:inherit;color:inherit;background:var(--wf-color-surface);border:1px solid var(--wf-color-line);border-radius:var(--wf-radius-1);max-width:100%}
input,textarea,select{padding:8px 10px;min-height:36px;width:100%}
button,.button-link{cursor:pointer;padding:10px 16px;min-height:36px;border-radius:var(--wf-radius-1);background:var(--wf-color-surface);border-color:var(--wf-color-line);color:var(--wf-color-ink);font-weight:var(--wf-font-weight-strong);text-decoration:none;display:inline-flex;align-items:center;justify-content:center}
.button[data-wf-variant=primary] :is(button,.button-link),.button[data-wf-primary=true] :is(button,.button-link){background:var(--wf-color-accent);border-color:var(--wf-color-accent);color:var(--wf-color-surface)}
.button[data-wf-variant=secondary] :is(button,.button-link){background:var(--wf-color-surface);border-color:var(--wf-color-line);color:var(--wf-color-ink)}
.node[data-wf-fill=accent] :is(button,.button-link){background:var(--wf-color-accent);border-color:var(--wf-color-accent);color:var(--wf-color-surface)}
.node[data-wf-fill=dark] :is(button,.button-link){background:var(--wf-color-ink);border-color:var(--wf-color-ink);color:var(--wf-color-surface)}
a{color:var(--wf-color-accent);text-decoration:none}
img{max-width:100%;display:block}
hr{margin:0;border:0;border-top:1px solid var(--wf-color-line)}
.placeholder{min-height:120px;border:1px dashed var(--wf-color-line);color:var(--wf-color-muted);background:var(--wf-color-background);display:grid;place-items:center}
.avatar{display:inline-grid;place-items:center;background:var(--wf-color-background);border-radius:50%;width:32px;height:32px;font-weight:var(--wf-font-weight-strong)}
.badge{font-size:12px;line-height:18px;padding:3px 8px;border-radius:4px;width:fit-content}
.choice{display:flex;align-items:flex-start;gap:12px}
.choice input{width:18px;height:18px;min-height:0;padding:0;flex:none}
.header,.footer{display:flex;flex-wrap:wrap;align-items:center;gap:12px}
.nav,.menu{display:flex;align-items:center;flex-wrap:wrap;gap:8px}
.nav>.node,.menu>.node{width:auto!important;margin:0}
.tabs{display:flex;flex-wrap:wrap;gap:4px;border-bottom:1px solid var(--wf-color-line)}
.tabs>.tab{color:var(--wf-color-muted);padding:10px 14px!important}
.tabs>.tab[data-wf-active=true]{color:var(--wf-color-accent);box-shadow:inset 0 -2px var(--wf-color-accent);font-weight:600}
:focus-visible{outline:2px solid var(--wf-color-accent);outline-offset:3px}
@media(max-width:520px){.sheet{padding:16px}.canvas{border-radius:10px}input,textarea,select{font-size:16px}}
"""


def _declarations(node: dict[str, Any], props: dict[str, Any], parent_flow: str, leaf: bool) -> dict[str, str]:
    kind, d = node["type"], {}
    flow = props.get("flow") or ("row" if kind == "row" else "grid" if kind == "grid" else "block")
    d["box-sizing"] = "border-box"
    d["position"] = "relative"
    d["min-width"] = "0"
    pos = props.get("pos")
    if pos in ("abs", "fixed"):
        d["position"] = "absolute"
        if "bottom" in props:
            d["bottom"] = f"{props['bottom']}px"
        if "top" in props or "bottom" not in props:
            d["top"] = f"{props.get('top', 0)}px"
        if "right" in props:
            d["right"] = f"{props['right']}px"
        if "left" in props or "right" not in props:
            d["left"] = f"{props.get('left', 0)}px"
        d["z-index"] = str(props.get("z") or (50 if kind == "dialog" else 35))
        if props.get("w") and props.get("w") != "fill":
            d["width"] = _len_css(props["w"])
            d["max-width"] = "100%"
        elif props.get("w") == "fill":
            d["width"] = "100%"
        if props.get("h"):
            d["height"] = _len_css(props["h"])
    else:
        if pos == "sticky":
            d["position"] = "sticky"
            if "bottom" in props:
                d["bottom"] = f"{props['bottom']}px"
            if "top" in props or "bottom" not in props:
                d["top"] = f"{props.get('top', 0)}px"
            d["z-index"] = str(props.get("z") or 10)
        elif props.get("z") is not None:
            d["z-index"] = str(props["z"])
        if props.get("w"):
            d["width"] = _len_css(props["w"])
            if props["w"] != "fill":
                d["max-width"] = "100%"
        if props.get("grow"):
            d["flex"] = f"{props['grow']} 1 0%"
        elif parent_flow == "row" and not props.get("w"):
            d["flex"] = "0 1 auto"
        if props.get("span") and parent_flow == "grid":
            d["grid-column"] = f"span {props['span']}"
        if props.get("h"):
            d["height"] = _len_css(props["h"])
        if props.get("mar"):
            d["margin"] = _space_css(props["mar"])
        if props.get("self") in _ALIGN:
            d["align-self"] = _ALIGN[props["self"]]
    if props.get("maxw"):
        d["max-width"] = _len_css(props["maxw"])
    if props.get("minh"):
        d["min-height"] = _len_css(props["minh"])
    if props.get("clip") == "true":
        d["overflow"] = "hidden"
        d["min-height"] = "0"
    if props.get("ratio"):
        d["aspect-ratio"] = str(props["ratio"])
        if not props.get("w"):
            d["width"] = "100%"
    if props.get("pad"):
        d["padding"] = _space_css(props["pad"])
    if props.get("fill") in _FILLS:
        d["background"] = _FILLS[props["fill"]]
    if props.get("line"):
        sides = {"t": "top", "r": "right", "b": "bottom", "l": "left"}
        for letter in str(props["line"]):
            if letter in sides:
                d[f"border-{sides[letter]}"] = "1px solid var(--wf-color-line)"
    if props.get("radius"):
        d["border-radius"] = f"{props['radius']}px"
        if not leaf:
            d["overflow"] = "hidden"
    if props.get("shadow") == "true":
        d["box-shadow"] = "var(--wf-shadow-2)"
    if not leaf:
        if flow == "block":
            d["display"] = "flow-root"
        elif flow == "grid":
            d["display"] = "grid"
            tracks = props.get("tracks")
            if tracks:
                parts = []
                for track in str(tracks).split(","):
                    track = track.strip()
                    if re.match(r"^\d+(?:\.\d+)?$", track):
                        parts.append(f"{track}px")
                    elif track.endswith("fr"):
                        parts.append(f"minmax(0,{track})")
                    else:
                        parts.append(track or "auto")
                d["grid-template-columns"] = " ".join(parts)
            else:
                d["grid-template-columns"] = f"repeat({int(_num(props, 'columns', 2))},minmax(0,1fr))"
        else:
            d["display"] = "flex"
            d["flex-direction"] = "column" if flow == "col" else "row"
            if props.get("wrap") == "true" and flow == "row":
                d["flex-wrap"] = "wrap"
        if flow != "block":
            row_gap = props.get("rgap", props.get("gap"))
            col_gap = props.get("cgap", props.get("gap"))
            if row_gap:
                d["row-gap"] = f"{row_gap}px"
            if col_gap:
                d["column-gap"] = f"{col_gap}px"
            if props.get("justify") in _JUSTIFY:
                d["justify-content"] = _JUSTIFY[props["justify"]]
            if props.get("align") in _ALIGN:
                d["align-items"] = _ALIGN[props["align"]]
    else:
        d["display"] = "block"
    return d


def _decl_text(decls: dict[str, str]) -> str:
    return ";".join(
        f"{k}:{v}" for k, v in decls.items()
        if _SAFE_CSS.match(str(v)) and "url(" not in str(v).lower() and "expression(" not in str(v).lower()
    )


def _link_as_button(node: dict[str, Any], props: dict[str, Any]) -> bool:
    return node["type"] == "link" and bool(props.get("fill") not in (None, "none") or props.get("line")
                                                   or (props.get("radius") and props.get("pad")))


def _text_decls(node: dict[str, Any], props: dict[str, Any], surface: str, parent_flow: str) -> dict[str, str]:
    kind = node["type"]
    label = node["label"] or node["attrs"].get("label", "")
    on_dark = surface in ("dark", "accent")
    fs = _num(props, "fs", 20 if kind == "heading" else 14)
    lh = _num(props, "lh", round(fs * 1.4))
    fw = int(_num(props, "fw", 0)) or (600 if kind == "heading" or props.get("bold") == "true" else 400)
    tone = props.get("tone")
    if on_dark:
        color = "color-mix(in srgb,var(--wf-color-surface) 72%,transparent)" if tone == "muted" else "var(--wf-color-surface)"
    elif tone == "muted":
        color = "var(--wf-color-muted)"
    elif kind == "link":
        color = "var(--wf-color-accent)"
    elif kind == "text":
        color = "var(--stencil-muted,var(--wf-color-muted))"
    else:
        color = "var(--wf-color-ink)"
    d = {"display": "block", "font-size": f"{fs:g}px", "line-height": f"{lh:g}px", "font-weight": str(fw), "color": color}
    if props.get("ta") in ("center", "right"):
        d["text-align"] = props["ta"]
    if kind == "link":
        d["text-decoration"] = "underline"
        d["text-underline-offset"] = "2px"
    if parent_flow == "row" and not (props.get("lines") and int(_num(props, "lines", 1)) > 1):
        d["white-space"] = "nowrap"
    else:
        d["overflow-wrap"] = "anywhere"
    if kind != "link" and not label:
        lines = max(1, int(_num(props, "lines", 1)))
        thickness = (0.5 + (fw - 400) * 0.0004) if props.get("fw") else (0.62 if kind == "heading" or props.get("bold") == "true" else 0.5)
        bar = max(4, round(fs * thickness))
        ink = min(bar, lh) if props.get("fw") else bar
        gap = max(0, round((lh - ink) / 2))
        rule = (f"repeating-linear-gradient(to bottom,transparent 0,transparent {gap}px,var(--wf-color-line) {gap}px,"
                f"var(--wf-color-line) {gap + ink}px,transparent {gap + ink}px,transparent {lh:g}px)")
        d["width"] = f"{_num(props, 'tw', 100):g}%"
        d["height"] = f"{lines * lh:g}px"
        d["border-radius"] = "2px"
        d["background"] = rule
    return d


def _text_inner(node: dict[str, Any], cls: str) -> str:
    kind = node["type"]
    label = node["label"] or node["attrs"].get("label", "")
    if kind == "link":
        href = _safe_url(node["attrs"].get("route") or node["attrs"].get("href") or "")
        return f'<a class="{cls}-t" href="{_attr(href)}">{_esc(label or "Link")}</a>'
    if label:
        return f'<span class="{cls}-t">{_esc(label)}</span>'
    return f'<i class="{cls}-t"></i>'


def _leaf_inner(node: dict[str, Any], props: dict[str, Any], surface: str, parent_flow: str) -> str:
    kind, label = node["type"], node["label"] or node["attrs"].get("label", "")
    href = _safe_url(node["attrs"].get("route") or node["attrs"].get("href") or "") if (node["attrs"].get("route") or node["attrs"].get("href")) else ""
    on_dark = surface in ("dark", "accent")
    ink = "color-mix(in srgb,var(--wf-color-surface) 72%,transparent)" if on_dark and props.get("tone") == "muted" else (
        "var(--wf-color-surface)" if on_dark else ("var(--wf-color-muted)" if props.get("tone") == "muted" else "var(--wf-color-ink)"))
    fs = _num(props, "fs", 20 if kind == "heading" else 14)
    lh = _num(props, "lh", round(fs * 1.4))
    fw = props.get("fw") or (600 if kind in ("heading", "button") or props.get("bold") == "true" else 400)
    align = props.get("ta")
    if kind == "button" or _link_as_button(node, props):
        target = href
        style = f"font-size:{min(fs, 15):g}px;border-radius:{int(_num(props, 'radius', 6))}px;"
        if target:
            return f'<a class="button-link" href="{_attr(target)}" style="{style}">{_esc(label or "Button")}</a>'
        return f'<button type="button" style="{style}">{_esc(label or "Button")}</button>'
    if kind in ("input", "field", "textarea", "select", "dropdown", "date"):
        control_id = f"wf-{node['line']}-{kind}"
        disabled = " disabled" if node["attrs"].get("disabled") == "true" else ""
        required = " required" if node["attrs"].get("required") == "true" else ""
        name = f' name="{_attr(node["attrs"].get("name", ""))}"' if node["attrs"].get("name") else ""
        placeholder = f' placeholder="{_attr(node["attrs"].get("placeholder", ""))}"' if node["attrs"].get("placeholder") else ""
        if kind in ("select", "dropdown"):
            control = f'<select id="{control_id}" aria-label="{_attr(label or "Select")}"{name}{disabled}{required}></select>'
        elif kind == "textarea":
            control = f'<textarea id="{control_id}" aria-label="{_attr(label or "Textarea")}"{name}{placeholder}{disabled}{required}></textarea>'
        else:
            input_type = "date" if kind == "date" else _attr(node["attrs"].get("type", "text"))
            control = f'<input id="{control_id}" type="{input_type}" aria-label="{_attr(label or "Input")}"{name}{placeholder}{disabled}{required}>'
        label_html = f'<label for="{control_id}" class="label">{_esc(label)}</label>' if label else ""
        return label_html + control
    if kind in ("checkbox", "radio", "toggle"):
        input_type = "radio" if kind == "radio" else "checkbox"
        role = ' role="switch"' if kind == "toggle" else ""
        checked = " checked" if node["attrs"].get("checked") == "true" else ""
        return f'<label class="choice"><input type="{input_type}"{role}{checked}><span>{_esc(label)}</span></label>'
    if kind == "slider":
        return '<input type="range" aria-label="Slider">'
    if kind == "progress":
        return f'<progress max="{_attr(node["attrs"].get("max", "100"))}" value="{_attr(node["attrs"].get("value", "0"))}"></progress>'
    if kind == "image":
        return f'<div class="placeholder" role="img" aria-label="{_attr(label or "Image placeholder")}">{_esc("Project image unavailable" if node["attrs"].get("asset") else "Image")}</div>'
    if kind == "chart":
        return '<div class="placeholder" role="img" aria-label="Empty chart">No data connected</div>'
    if kind == "avatar":
        return f'<span class="avatar">{_esc((node["attrs"].get("initials") or label or "?")[:2])}</span>'
    if kind == "divider":
        return "<hr>"
    if kind == "spacer":
        return ""
    if kind in ("column", "badge", "tab"):
        return f'<span class="label">{_esc(label)}</span>' if label else ""
    return f'<div class="label">{_esc(label)}</div>' if label else ""


def _surface_for(props: dict[str, Any], fallback: str) -> str:
    fill = props.get("fill")
    return fill if fill not in (None, "none") else fallback


def _render_node(node: dict[str, Any], parent_flow: str, counter: list[int], rules: list[str], surface: str = "",
                 breakpoint: int = 768, depth: int = 0, budget: list[int] | None = None, multiplier: int = 1) -> str:
    if budget is None:
        budget = [0, 0]
    if depth > _LAYOUT_DEPTH_LIMIT:
        raise ValueError("Layout nesting is too deep to draw.")
    budget[0] += 1
    if budget[0] > _LAYOUT_NODE_LIMIT:
        raise ValueError("Layout has too many nodes to draw.")
    index = counter[0]
    counter[0] += 1
    cls = f"d{index}"
    base = dict(node["attrs"])
    over = _parse_overrides(base.get("at768", "")) if base.get("at768") else None
    merged = {**base}
    if over:
        for key, value in over.items():
            if value == "-":
                merged.pop(key, None)
            else:
                merged[key] = value
    leaf = not node["children"] and (node["type"] in _LEAVES or node["type"] == "box")
    show = base.get("show")
    flow = base.get("flow") or ("row" if node["type"] == "row" else "grid" if node["type"] == "grid" else "block")
    root_props = {**base, "w": None, "mar": None, "pos": None} if node["type"] == "screen" else base
    root_props = {k: v for k, v in root_props.items() if v is not None}
    decls = _declarations(node, root_props, parent_flow, leaf)
    if over:
        merged_root = {**merged, "w": None, "mar": None, "pos": None} if node["type"] == "screen" else merged
        merged_root = {k: v for k, v in merged_root.items() if v is not None}
        next_decls = _declarations(node, merged_root, parent_flow, leaf)
        delta = {k: next_decls.get(k, "initial") for k in sorted(set(decls) | set(next_decls)) if decls.get(k) != next_decls.get(k)}
        if delta:
            rules.append(f"@media(max-width:{breakpoint}px){{.{cls}{{{_decl_text(delta)}}}}}")
    if show == "desktop":
        rules.append(f"@media(max-width:{breakpoint}px){{.{cls}{{display:none!important}}}}")
    if show == "mobile":
        rules.append(f"@media(min-width:{breakpoint + 1}px){{.{cls}{{display:none!important}}}}")
    if node["type"] == "screen" and any(child["type"] == "footer" for child in node["children"]):
        decls["display"] = "flex"
        decls["flex-direction"] = "column"
        decls["min-height"] = "100vh"
    rules.append(f".{cls}{{{_decl_text(decls)}}}")
    here = _surface_for(base, surface)
    text_leaf = leaf and node["type"] in _TEXT_LEAVES and not _link_as_button(node, base)
    if text_leaf:
        text_decls = _text_decls(node, base, here, parent_flow)
        rules.append(f".{cls}-t{{{_decl_text(text_decls)}}}")
        if over:
            merged_text = _text_decls(node, merged, _surface_for(merged, surface), parent_flow)
            text_delta = {k: merged_text.get(k, "initial") for k in sorted(set(text_decls) | set(merged_text)) if text_decls.get(k) != merged_text.get(k)}
            if text_delta:
                rules.append(f"@media(max-width:{breakpoint}px){{.{cls}-t{{{_decl_text(text_delta)}}}}}")
        inner_html = _text_inner(node, cls)
    else:
        inner_html = _leaf_inner(node, base, here, parent_flow) if leaf else ""
    change = base.get("change") if base.get("change") not in (None, "existing") else ""
    outline = ""
    if change in ("add", "edit", "remove"):
        colour = "var(--wf-color-danger)" if change == "remove" else "var(--wf-color-accent)"
        outline = f"outline:2px dashed {colour};outline-offset:2px;"
    if outline:
        rules.append(f".{cls}{{{outline}}}")
    tag = _TAGS.get(node["type"], "div") if not leaf else "div"
    label = node["label"] or base.get("label", "")
    metadata = "".join(f' data-wf-{_attr(k)}="{_attr(v)}"' for k, v in base.items() if re.match(r"^[A-Za-z][\w-]*$", k))
    route_attr = f' data-route="{_attr(_safe_url(base["route"]))}"' if base.get("route") else ""
    show_attr = f' data-show="{_attr(show)}"' if show and show not in ("any",) else ""
    label_attr = f' data-label="{_attr(label[:80])}"' if label and leaf else ""
    plain = " plain" if (
        node["type"] in _TRANSPARENT
        or (node["type"] not in _CONTAINERS and node["type"] != "box" and node["type"] not in {"badge", "tab", "column"})
    ) else ""
    shell_attr = " data-project-shell" if base.get("project_shell") == "true" else ""
    copies = max(1, min(50, int(_num(base, "rep", 1))))
    budget[1] += copies * multiplier
    if budget[1] > _LAYOUT_EXPANDED_LIMIT:
        raise ValueError("Layout expands to too many elements to draw.")
    children = "".join(
        _render_node(child, flow, counter, rules, here, breakpoint, depth + 1, budget, multiplier * copies)
        for child in node["children"]
    ) if not leaf else ""
    content = inner_html if not node["type"].startswith("slot") else children
    if node["type"] == "slot":
        children = ""
    type_class = _attr(node["type"])
    if _link_as_button(node, base):
        type_class += " button"
    one = (f'<{tag} class="node{plain} {type_class} {cls}" data-line="{node["line"]}" data-type="{_attr(node["type"])}"'
           f'{show_attr}{route_attr}{label_attr}{shell_attr}{metadata} style="">'
           f'{content}{children}</{tag}>')
    if copies == 1:
        return one
    item_labels = [part.strip() for part in str(base.get("items") or "").split("|") if part.strip()]
    if len(item_labels) > 1:
        def find_label(current: dict[str, Any], allow_image: bool = False) -> str:
            own = current["label"] or current["attrs"].get("label", "")
            if (allow_image or current["type"] != "image") and own:
                return own
            for child in current["children"]:
                found = find_label(child, allow_image)
                if found:
                    return found
            return ""

        first_label = label or find_label(node) or find_label(node, True)
        if first_label:
            escaped_first = _esc(first_label)
            first_attr = _attr(first_label[:80])
            out = []
            for i in range(copies):
                next_label = item_labels[i] if i < len(item_labels) else ""
                if not next_label or next_label == first_label:
                    out.append(one)
                else:
                    out.append(
                        one.replace(f">{escaped_first}<", f">{_esc(next_label)}<")
                        .replace(f'data-label="{first_attr}"', f'data-label="{_attr(next_label[:80])}"')
                    )
            return "".join(out)
    return one * copies


def _has_type(node: dict[str, Any], wanted: str) -> bool:
    stack = [node]
    while stack:
        current = stack.pop()
        if current["type"] == wanted:
            return True
        stack.extend(current["children"])
    return False


def _mark_shell(node: dict[str, Any]) -> dict[str, Any]:
    root = {**node, "attrs": {**node["attrs"], "project_shell": "true"}, "children": []}
    stack = [(node, root)]
    while stack:
        source, target = stack.pop()
        for child in source["children"]:
            copy = {**child, "attrs": {**child["attrs"], "project_shell": "true"}, "children": []}
            target["children"].append(copy)
            stack.append((child, copy))
    return root


def _with_shell(page: dict[str, Any], stencil_base: dict[str, Any] | None) -> dict[str, Any]:
    shell = str((stencil_base or {}).get("shell") or "")
    attrs = page.get("attrs") or {}
    if not shell or attrs.get("uses") or attrs.get("layer") in {"backend", "ajax", "guidance"}:
        return page
    base = parse_stencil('screen "Project shell"\n' + shell)
    if not base:
        return page
    header = next((child for child in base["children"] if child["type"] == "header"), None)
    footer = next((child for child in base["children"] if child["type"] == "footer"), None)
    children = list(page["children"])
    if header and not _has_type(page, "header"):
        children.insert(0, _mark_shell(header))
    if footer and not _has_type(page, "footer"):
        children.append(_mark_shell(footer))
    return {**page, "children": children}


def render_stencil_html(*, route: str = "", name: str = "Page", stencil: str | list[str],
                        style: dict[str, Any] | None = None, project_folder: str | Path | None = None,
                        stencil_base: dict[str, Any] | None = None, page_id: str | None = None) -> str:
    """Render one stencil screen to deterministic, static, standalone HTML."""
    page = parse_stencil(stencil, page_id)
    title = (name or route or "Page")[:120]
    if page is None:
        page = {"type": "screen", "label": title, "attrs": {"layout": "v2", "vw": "1440", "ph": "900", "bg": "white"},
                "children": [], "line": 1}
    page = _with_shell(page, stencil_base)
    base, template_css = _base_css(style, project_folder, stencil_base)
    style_css = base_style.to_css(style or {})
    theme_css, body_class = _theme_css(stencil_base if page["attrs"].get("layer") not in {"backend", "ajax"} else None)
    is_v2 = page["attrs"].get("layout") == "v2"
    breakpoint = max(240, min(4000, int(_num(page["attrs"], "breakpoint", 768))))
    vw = max(240, min(4000, int(_num(page["attrs"], "vw", 1440))))
    ph = max(100, min(60000, int(_num(page["attrs"], "ph", 900))))
    rules: list[str] = []
    counter = [0]
    try:
        body = _render_node(page, "block", counter, rules, breakpoint=breakpoint)
    except ValueError as exc:
        rules = []
        body = (f'<div class="node plain d0" data-line="1" data-type="screen">'
                f'<div class="label">{_esc(str(exc)[:160])}</div></div>')
    note = page["attrs"].get("note")
    note_html = f'<div class="wf-note" role="note">{_esc(str(note)[:160])}</div>' if note else ""
    layout_css = "\n".join(rules)
    if is_v2:
        bg = _FILLS.get(page["attrs"].get("bg", "white"), _FILLS["white"])
        canvas = (f'<div class="sheet" style="--page-width:{vw}px"><div class="canvas" style="background:{bg};min-height:{ph}px">'
                  f'{note_html}{body}</div></div>')
    else:
        canvas = f'<div class="sheet" style="--page-width:960px"><div class="canvas">{note_html}{body}</div></div>'
    doc = (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f'<title>{_esc(title)}</title><style>{style_css}\n{template_css}\n{_CORE_CSS}\n{theme_css}\n{layout_css}</style>'
        f'</head><body{(" class=" + chr(34) + body_class + chr(34)) if body_class else ""}>{canvas}</body></html>'
    )
    html = sanitise_html(doc)
    # sanitise_html strips meta http-equiv; re-insert the strict CSP it removed.
    return html.replace('<meta charset="utf-8">', '<meta charset="utf-8">' + _CSP, 1)


def render_page(*, project_id: int = 0, project_name: str = "", route: str = "", name: str = "",
                stencil: str | list[str], style: dict[str, Any] | None = None,
                controls: dict[str, Any] | None = None, out_dir: Path | str,
                provider: str = "", model: str = "", settings: dict[str, Any] | None = None,
                note: str = "", project_folder: str | Path | None = None,
                stencil_base: dict[str, Any] | None = None, page_id: str | None = None) -> dict[str, Any]:
    """Render one page deterministically into ``out_dir`` (a scratch folder).

    ``controls`` and the model/provider arguments are kept for signature compatibility with the
    previous dry-run caller; the deterministic renderer reads only the stencil, style and theme.
    """
    target = check_output_dir(out_dir)
    safe = re.sub(r"[^a-z0-9-]+", "-", (name or "page").lower()).strip("-")[:60] or "page"
    html = render_stencil_html(route=route, name=name, stencil=stencil, style=style,
                               project_folder=project_folder, stencil_base=stencil_base, page_id=page_id)
    path = target / f"{safe}.html"
    path.write_text(html, encoding="utf-8")
    base, _ = _base_css(style, project_folder, stencil_base)
    return {"html": str(path), "chars": len(html), "prompt_chars": 0, "deterministic": True,
            "template": base.name}
