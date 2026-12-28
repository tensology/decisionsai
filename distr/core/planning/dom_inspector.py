"""DOM element map, source provenance matcher, visual pins, and safe local live-preview proxy.

Element maps live at planning/<screen_id>.elements.json and visual pin annotations
live at planning/<screen_id>.pins.json beside the captured screenshots.
"""
from __future__ import annotations

import json
import logging
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

logger = logging.getLogger(__name__)

_SCREEN = re.compile(r"^[A-Za-z][\w-]{0,63}$")
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
_MAX_ELEMENTS = 200
_MAX_PINS = 100
_VALID_INTENTS = ("layout", "copy", "reorder", "remove", "restyle", "note")

_TEMPLATE_EXTS = {
    ".html", ".htm", ".jinja", ".jinja2", ".j2",
    ".jsx", ".tsx", ".vue", ".svelte", ".ejs", ".hbs",
}
_SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv",
    "dist", "build", ".next", ".nuxt", ".planning", "coverage", ".pytest_cache",
}
_MAX_SCAN_FILES = 180
_MAX_SCAN_BYTES = 256_000

_STYLE_KEYS = (
    "display", "gap", "padding", "margin",
    "fontSize", "fontWeight", "color", "bg", "radius",
)

# Executed inside Playwright after desktop capture to record visible DOM boxes.
JS_EXTRACT_ELEMENTS = r"""() => {
  const MAX = 200;
  const selectorQuery = [
    'header', 'nav', 'main', 'section', 'article', 'aside', 'footer', 'form',
    'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'p', 'a', 'button',
    'input', 'select', 'textarea', 'label', 'img', 'table',
    '[role="button"]', '[role="link"]', '[role="tab"]', '[role="navigation"]',
    '[data-testid]', '[data-component]'
  ].join(',');

  const cssEscape = (val) => String(val || '').replace(/[^a-zA-Z0-9_-]/g, (ch) => '\\' + ch);

  const buildSelector = (el) => {
    if (el.id) return '#' + cssEscape(el.id);
    const tid = el.getAttribute && el.getAttribute('data-testid');
    if (tid) return `[data-testid="${String(tid).replace(/"/g, '\\"')}"]`;
    const parts = [];
    let cur = el;
    let depth = 0;
    while (cur && cur.nodeType === 1 && depth < 4) {
      let part = cur.tagName.toLowerCase();
      if (cur.id) {
        parts.unshift('#' + cssEscape(cur.id));
        break;
      }
      const cls = typeof cur.className === 'string'
        ? cur.className.trim().split(/\s+/).filter((c) => c && c.length < 36 && !/[:\[\]\/]/.test(c)).slice(0, 2)
        : [];
      if (cls.length) part += '.' + cls.map(cssEscape).join('.');
      const parent = cur.parentElement;
      if (parent) {
        const sameTag = [...parent.children].filter((c) => c.tagName === cur.tagName);
        if (sameTag.length > 1) {
          part += `:nth-of-type(${sameTag.indexOf(cur) + 1})`;
        }
      }
      parts.unshift(part);
      cur = parent;
      depth += 1;
    }
    return parts.join(' > ');
  };

  const vw = Math.max(window.innerWidth || 0, document.documentElement.clientWidth || 1440);
  const vh = Math.max(
    document.documentElement.scrollHeight || 0,
    document.body ? document.body.scrollHeight : 0,
    window.innerHeight || 900
  );
  const sx = window.scrollX || 0;
  const sy = window.scrollY || 0;
  const nodes = [...document.querySelectorAll(selectorQuery)];
  const out = [];
  const seen = new Set();

  for (const el of nodes) {
    if (out.length >= MAX) break;
    if (seen.has(el)) continue;
    seen.add(el);
    const st = getComputedStyle(el);
    if (!st || st.display === 'none' || st.visibility === 'hidden' || parseFloat(st.opacity || '1') <= 0.02) {
      continue;
    }
    const r = el.getBoundingClientRect();
    if (!r || r.width < 6 || r.height < 6) continue;
    const x = Math.round(r.left + sx);
    const y = Math.round(r.top + sy);
    const w = Math.round(r.width);
    const h = Math.round(r.height);
    if (x + w < 0 || y + h < 0) continue;

    const rawText = (el.innerText || el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.getAttribute('alt') || '')
      .replace(/\s+/g, ' ')
      .trim()
      .slice(0, 160);
    const classes = typeof el.className === 'string'
      ? el.className.trim().split(/\s+/).filter(Boolean).slice(0, 8)
      : [];

    out.push({
      id: `el-${out.length + 1}`,
      selector: buildSelector(el).slice(0, 220),
      tag: el.tagName.toLowerCase(),
      role: (el.getAttribute('role') || '').slice(0, 40),
      text: rawText,
      attrs: {
        id: (el.id || '').slice(0, 80),
        testid: (el.getAttribute('data-testid') || '').slice(0, 80),
        component: (el.getAttribute('data-component') || '').slice(0, 80),
        classes,
      },
      rect: { x: Math.max(0, x), y: Math.max(0, y), w, h },
      styles: {
        display: (st.display || '').slice(0, 32),
        gap: (st.gap && st.gap !== 'normal' ? st.gap : '').slice(0, 32),
        padding: (st.padding || '').slice(0, 40),
        margin: (st.margin || '').slice(0, 40),
        fontSize: (st.fontSize || '').slice(0, 24),
        fontWeight: (st.fontWeight || '').slice(0, 24),
        color: (st.color || '').slice(0, 40),
        bg: (st.backgroundColor || '').slice(0, 40),
        radius: (st.borderRadius || '').slice(0, 32),
      },
    });
  }

  return {
    viewport: { width: Math.round(vw), height: Math.round(vh) },
    concrete_url: String(window.location.href || ''),
    elements: out,
  };
}"""


def _clamp_num(value: Any, lo: float, hi: float, default: float = 0.0) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    if num != num or num in (float("inf"), float("-inf")):
        return default
    return max(lo, min(hi, num))


def _clean_source_hint(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    file_path = str(raw.get("file") or "").strip()[:240]
    if not file_path or ".." in Path(file_path).parts:
        return {}
    try:
        line = int(raw.get("line") or 0)
    except (TypeError, ValueError):
        line = 0
    if line < 1:
        return {}
    kind = str(raw.get("match_kind") or "").strip()[:32]
    return {"file": file_path, "line": line, "match_kind": kind}


def normalize_element(raw: Any, index: int = 1) -> dict[str, Any] | None:
    """Normalize one DOM element entry; returns None if rect is invalid."""
    if not isinstance(raw, dict):
        return None
    rect_raw = raw.get("rect")
    if not isinstance(rect_raw, dict):
        return None
    x = round(_clamp_num(rect_raw.get("x"), 0.0, 100_000.0, 0.0), 1)
    y = round(_clamp_num(rect_raw.get("y"), 0.0, 100_000.0, 0.0), 1)
    w = round(_clamp_num(rect_raw.get("w"), 0.0, 100_000.0, 0.0), 1)
    h = round(_clamp_num(rect_raw.get("h"), 0.0, 100_000.0, 0.0), 1)
    if w <= 0 or h <= 0:
        return None

    tag = re.sub(r"[^a-zA-Z0-9_-]", "", str(raw.get("tag") or "div")).lower()[:32] or "div"
    el_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(raw.get("id") or f"el-{index}"))[:48] or f"el-{index}"
    selector = str(raw.get("selector") or tag).strip()[:220]
    role = re.sub(r"[^a-zA-Z0-9_-]", "", str(raw.get("role") or "")).lower()[:40]
    text = re.sub(r"\s+", " ", str(raw.get("text") or "")).strip()[:160]

    styles_raw = raw.get("styles") if isinstance(raw.get("styles"), dict) else {}
    styles = {key: str(styles_raw.get(key) or "").strip()[:64] for key in _STYLE_KEYS}

    attrs_raw = raw.get("attrs") if isinstance(raw.get("attrs"), dict) else {}
    classes_raw = attrs_raw.get("classes") if isinstance(attrs_raw.get("classes"), list) else []
    attrs = {
        "id": str(attrs_raw.get("id") or "").strip()[:80],
        "testid": str(attrs_raw.get("testid") or "").strip()[:80],
        "component": str(attrs_raw.get("component") or "").strip()[:80],
        "classes": [str(c).strip()[:64] for c in classes_raw[:12] if isinstance(c, str) and c.strip()],
    }

    entry: dict[str, Any] = {
        "id": el_id,
        "selector": selector,
        "tag": tag,
        "role": role,
        "text": text,
        "rect": {"x": x, "y": y, "w": w, "h": h},
        "styles": styles,
        "source_hint": _clean_source_hint(raw.get("source_hint")),
    }
    if any(attrs.values()):
        entry["attrs"] = attrs
    return entry


def normalize_element_map(payload: dict | None, *, source_file: str = "") -> dict[str, Any]:
    """Validate and bound a captured per-screen DOM element map."""
    data = payload if isinstance(payload, dict) else {}
    vp_raw = data.get("viewport") if isinstance(data.get("viewport"), dict) else {}
    vp_w = int(_clamp_num(vp_raw.get("width"), 100, 10_000, 1440))
    vp_h = int(_clamp_num(vp_raw.get("height"), 100, 100_000, 900))
    concrete_url = str(data.get("concrete_url") or "").strip()[:500]
    src_file = str(source_file or data.get("source_file") or "").strip()[:240]

    elements: list[dict[str, Any]] = []
    raw_items = data.get("elements") if isinstance(data.get("elements"), list) else []
    for idx, item in enumerate(raw_items, start=1):
        if len(elements) >= _MAX_ELEMENTS:
            break
        norm = normalize_element(item, index=idx)
        if norm is not None:
            elements.append(norm)

    return {
        "v": 1,
        "viewport": {"width": vp_w, "height": vp_h},
        "concrete_url": concrete_url,
        "source_file": src_file,
        "elements": elements,
    }


def _candidate_source_files(root: Path, page_source_file: str = "") -> list[Path]:
    """Collect project template/component files in priority order, bounded for speed."""
    root = root.resolve()
    candidates: list[Path] = []
    seen: set[Path] = set()

    def _add(path: Path) -> None:
        try:
            resolved = path.resolve()
            resolved.relative_to(root)
        except (OSError, ValueError):
            return
        if resolved in seen or not resolved.is_file():
            return
        if resolved.suffix.lower() not in _TEMPLATE_EXTS:
            return
        try:
            if resolved.stat().st_size > _MAX_SCAN_BYTES:
                return
        except OSError:
            return
        seen.add(resolved)
        candidates.append(resolved)

    if page_source_file:
        primary = root / page_source_file
        _add(primary)
        if primary.parent.is_dir():
            try:
                for sibling in sorted(primary.parent.iterdir()):
                    _add(sibling)
            except OSError:
                pass

    preferred_dirs = ("templates", "src", "components", "pages", "app", "views", "frontend")
    roots_to_walk: list[Path] = []
    for name in preferred_dirs:
        sub = root / name
        if sub.is_dir():
            roots_to_walk.append(sub)
    roots_to_walk.append(root)

    for base in roots_to_walk:
        if len(candidates) >= _MAX_SCAN_FILES:
            break
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS and not d.startswith("."))
            for fname in sorted(filenames):
                if len(candidates) >= _MAX_SCAN_FILES:
                    break
                p = Path(dirpath) / fname
                if p.suffix.lower() in _TEMPLATE_EXTS:
                    _add(p)
    return candidates


def _extract_search_tokens(element: dict[str, Any]) -> dict[str, Any]:
    attrs = element.get("attrs") if isinstance(element.get("attrs"), dict) else {}
    selector = str(element.get("selector") or "")
    testid = str(attrs.get("testid") or "").strip()
    if not testid:
        m = re.search(r'\[data-testid=["\']([^"\']+)["\']\]', selector)
        if m:
            testid = m.group(1).strip()

    dom_id = str(attrs.get("id") or "").strip()
    if not dom_id:
        m = re.search(r"#([A-Za-z_][\w-]*)", selector)
        if m:
            dom_id = m.group(1).strip()

    component = str(attrs.get("component") or "").strip()
    classes = list(attrs.get("classes") or [])
    if not classes and selector:
        classes = re.findall(r"\.([A-Za-z_][\w-]*)", selector)
    # Filter out ultra-generic single-letter/utility classes when looking for distinctive class matches.
    distinct_classes = [c for c in classes if len(c) >= 4 and not re.match(r"^(flex|grid|block|text|bg|px|py|mx|my|mt|mb|ml|mr|p|m|w|h|gap)-", c)]

    tag = str(element.get("tag") or "").lower().strip()
    text = re.sub(r"\s+", " ", str(element.get("text") or "")).strip()
    return {
        "testid": testid,
        "id": dom_id,
        "component": component,
        "classes": distinct_classes,
        "tag": tag,
        "text": text,
    }


def _match_in_lines(lines: list[str], tokens: dict[str, Any]) -> tuple[int, str] | None:
    """Return (1-based line, match_kind) for the highest-confidence match in file lines."""
    testid = tokens["testid"]
    if testid:
        pat = re.compile(rf'data-testid\s*=\s*["\']{re.escape(testid)}["\']')
        for idx, ln in enumerate(lines, start=1):
            if pat.search(ln):
                return idx, "testid"

    dom_id = tokens["id"]
    if dom_id:
        pat = re.compile(rf'\bid\s*=\s*["\']{re.escape(dom_id)}["\']')
        for idx, ln in enumerate(lines, start=1):
            if pat.search(ln):
                return idx, "id"

    comp = tokens["component"]
    if comp:
        pat = re.compile(rf'(?:data-component\s*=\s*["\']{re.escape(comp)}["\']|<{re.escape(comp)}\b)')
        for idx, ln in enumerate(lines, start=1):
            if pat.search(ln):
                return idx, "component"

    text = tokens["text"]
    if len(text) >= 3:
        snippet = text[:60]
        for idx, ln in enumerate(lines, start=1):
            if snippet in ln:
                return idx, "text"
        # Try case-insensitive match on first 36 chars if exact case missed.
        low = text[:36].lower()
        for idx, ln in enumerate(lines, start=1):
            if low in ln.lower():
                return idx, "text"

    for cls in tokens["classes"][:4]:
        pat = re.compile(rf'(?:class|className)\s*=\s*["\'][^"\']*\b{re.escape(cls)}\b')
        for idx, ln in enumerate(lines, start=1):
            if pat.search(ln):
                return idx, "class"

    tag = tokens["tag"]
    if tag and len(text) >= 3:
        head_word = text.split()[0]
        if len(head_word) >= 3:
            pat = re.compile(rf"<{re.escape(tag)}\b", re.IGNORECASE)
            for idx, ln in enumerate(lines, start=1):
                if pat.search(ln) and head_word.lower() in ln.lower():
                    return idx, "tag_text"
    return None


def match_element_source(
    project_root: str | Path,
    page_source_file: str,
    element: dict[str, Any],
    *,
    _file_cache: dict[Path, list[str]] | None = None,
    _candidates: list[Path] | None = None,
) -> dict[str, Any]:
    """Resolve an element's text/id/class/data-testid/component to a project file:line."""
    if not project_root or not isinstance(element, dict):
        return {}
    root = Path(project_root).expanduser()
    if not root.is_dir():
        return {}
    root = root.resolve()
    tokens = _extract_search_tokens(element)
    if not any((tokens["testid"], tokens["id"], tokens["component"], tokens["classes"], tokens["text"])):
        return {}

    files = _candidates if _candidates is not None else _candidate_source_files(root, page_source_file)
    cache = _file_cache if _file_cache is not None else {}

    best_rank = 99
    best_result: dict[str, Any] = {}
    rank_map = {"testid": 1, "id": 2, "component": 3, "text": 4, "class": 5, "tag_text": 6}

    for path in files:
        lines = cache.get(path)
        if lines is None:
            try:
                lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
            except OSError:
                lines = []
            cache[path] = lines
        if not lines:
            continue
        hit = _match_in_lines(lines, tokens)
        if not hit:
            continue
        line_no, kind = hit
        rank = rank_map.get(kind, 10)
        # Prefer page_source_file slightly when tied.
        if rank < best_rank:
            best_rank = rank
            rel = path.relative_to(root).as_posix()
            best_result = {"file": rel, "line": line_no, "match_kind": kind}
            if rank <= 2:
                break
    return best_result


def enrich_element_sources(element_map: dict[str, Any], project_root: str | Path) -> dict[str, Any]:
    """Attach source_hint {file, line, match_kind} to elements missing one."""
    if not project_root or not isinstance(element_map, dict):
        return element_map
    root = Path(project_root).expanduser()
    if not root.is_dir():
        return element_map
    page_source = str(element_map.get("source_file") or "")
    candidates = _candidate_source_files(root, page_source)
    if not candidates:
        return element_map
    cache: dict[Path, list[str]] = {}
    out_elements = []
    for el in element_map.get("elements") or []:
        if not isinstance(el, dict):
            continue
        if el.get("source_hint") and el["source_hint"].get("file"):
            out_elements.append(el)
            continue
        hint = match_element_source(root, page_source, el, _file_cache=cache, _candidates=candidates)
        if hint:
            out_elements.append({**el, "source_hint": hint})
        else:
            out_elements.append(el)
    return {**element_map, "elements": out_elements}


def _atomic_write_json(path: Path, payload: dict[str, Any], prefix: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    staged = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent, prefix=prefix, delete=False
        ) as stream:
            staged = Path(stream.name)
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(staged, path)
        staged = None
    finally:
        if staged is not None and staged.exists():
            staged.unlink()


def _validate_screen_id(screen_id: str) -> str:
    sid = str(screen_id or "").strip()
    if not _SCREEN.fullmatch(sid):
        raise ValueError("Invalid page id.")
    return sid


def _elements_file(folder: str, screen_id: str, root_path: str = "") -> Path:
    from distr.core.planning.iface_shots import _planning_dir

    sid = _validate_screen_id(screen_id)
    return _planning_dir(folder, root_path) / f"{sid}.elements.json"


def _pins_file(folder: str, screen_id: str, root_path: str = "") -> Path:
    from distr.core.planning.iface_shots import _planning_dir

    sid = _validate_screen_id(screen_id)
    return _planning_dir(folder, root_path) / f"{sid}.pins.json"


def save_element_map(
    folder: str,
    screen_id: str,
    payload: dict[str, Any],
    root_path: str = "",
    *,
    source_file: str = "",
) -> dict[str, Any]:
    """Normalize and atomically persist planning/<screen_id>.elements.json."""
    clean = normalize_element_map(payload, source_file=source_file)
    path = _elements_file(folder, screen_id, root_path)
    _atomic_write_json(path, clean, prefix=".elements-")
    return clean


def load_element_map(
    folder: str,
    screen_id: str,
    root_path: str = "",
    *,
    source_file: str = "",
) -> dict[str, Any] | None:
    """Read planning/<screen_id>.elements.json (or legacy planning/) if present."""
    from distr.core.planning.iface_shots import _legacy_dir

    sid = _validate_screen_id(screen_id)
    candidates: list[Path] = []
    if str(folder or "").strip() or str(root_path or "").strip():
        try:
            candidates.append(_elements_file(folder, sid, root_path))
        except ValueError:
            pass
    legacy = _legacy_dir(folder)
    if legacy is not None:
        candidates.append(legacy / f"{sid}.elements.json")
    for path in candidates:
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeError):
            continue
        if isinstance(raw, dict):
            return normalize_element_map(raw, source_file=source_file or str(raw.get("source_file") or ""))
    return None


def normalize_pins(raw_pins: Any) -> list[dict[str, Any]]:
    """Validate and bound visual pin annotations for a screen."""
    if not isinstance(raw_pins, list):
        return []
    out: list[dict[str, Any]] = []
    now = datetime.now(timezone.utc).isoformat()
    seen_ids: set[str] = set()
    for idx, raw in enumerate(raw_pins, start=1):
        if len(out) >= _MAX_PINS:
            break
        if not isinstance(raw, dict):
            continue
        pin_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(raw.get("id") or f"pin-{idx}"))[:48] or f"pin-{idx}"
        if pin_id in seen_ids:
            pin_id = f"{pin_id}-{idx}"
        seen_ids.add(pin_id)

        x_pct = round(_clamp_num(raw.get("x_pct"), 0.0, 100.0, 50.0), 2)
        y_pct = round(_clamp_num(raw.get("y_pct"), 0.0, 100.0, 50.0), 2)
        rect_raw = raw.get("rect")
        rect: dict[str, float] = {}
        if isinstance(rect_raw, dict):
            w = round(_clamp_num(rect_raw.get("w"), 0.0, 100_000.0, 0.0), 1)
            h = round(_clamp_num(rect_raw.get("h"), 0.0, 100_000.0, 0.0), 1)
            if w > 0 and h > 0:
                rect = {
                    "x": round(_clamp_num(rect_raw.get("x"), 0.0, 100_000.0, 0.0), 1),
                    "y": round(_clamp_num(rect_raw.get("y"), 0.0, 100_000.0, 0.0), 1),
                    "w": w,
                    "h": h,
                }
        intent = str(raw.get("intent") or "note").strip().lower()
        if intent not in _VALID_INTENTS:
            intent = "note"
        note = str(raw.get("note") or "").strip()[:1000]
        selector = str(raw.get("selector") or "").strip()[:220]
        source_hint = _clean_source_hint(raw.get("source_hint"))
        created_at = str(raw.get("created_at") or now).strip()[:64]
        out.append({
            "id": pin_id,
            "selector": selector,
            "x_pct": x_pct,
            "y_pct": y_pct,
            "rect": rect,
            "intent": intent,
            "note": note,
            "source_hint": source_hint,
            "created_at": created_at,
        })
    return out


def load_pins(folder: str, screen_id: str, root_path: str = "") -> list[dict[str, Any]]:
    """Read planning/<screen_id>.pins.json (or legacy planning/)."""
    from distr.core.planning.iface_shots import _legacy_dir

    sid = _validate_screen_id(screen_id)
    candidates: list[Path] = []
    if str(folder or "").strip() or str(root_path or "").strip():
        try:
            candidates.append(_pins_file(folder, sid, root_path))
        except ValueError:
            pass
    legacy = _legacy_dir(folder)
    if legacy is not None:
        candidates.append(legacy / f"{sid}.pins.json")
    for path in candidates:
        if not path.is_file():
            continue
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeError):
            continue
        if isinstance(raw, dict):
            return normalize_pins(raw.get("pins"))
        if isinstance(raw, list):
            return normalize_pins(raw)
    return []


def save_pins(folder: str, screen_id: str, pins: list[dict[str, Any]], root_path: str = "") -> list[dict[str, Any]]:
    """Normalize and atomically persist planning/<screen_id>.pins.json."""
    clean = normalize_pins(pins)
    path = _pins_file(folder, screen_id, root_path)
    _atomic_write_json(path, {"v": 1, "screen_id": _validate_screen_id(screen_id), "pins": clean}, prefix=".pins-")
    return clean


def _page_source_file_for_screen(workspace: dict, screen_id: str) -> str:
    sitemap = workspace.get("sitemap") if isinstance(workspace.get("sitemap"), dict) else {}
    for node in sitemap.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        if str(node.get("id") or "") == screen_id or str(node.get("screen_id") or "") == screen_id:
            src = str(node.get("source_file") or node.get("template") or node.get("file") or "").strip()
            if src:
                return src
    return ""


def workspace_element_map(workspace_id: int, screen_id: str) -> dict[str, Any]:
    """Return the captured element map with resolved source hints for one screen."""
    from distr.core.planning.iface_shots import _load

    sid = _validate_screen_id(screen_id)
    workspace, project = _load(workspace_id)
    folder = project.folder_location or ""
    root_path = str(workspace.get("root_path") or "")
    page_source = _page_source_file_for_screen(workspace, sid)
    loaded = load_element_map(folder, sid, root_path, source_file=page_source)
    if loaded is None:
        return {
            "screen_id": sid,
            "has_elements": False,
            "viewport": {"width": 1440, "height": 900},
            "concrete_url": "",
            "source_file": page_source,
            "elements": [],
        }
    enriched = enrich_element_sources(loaded, folder)
    return {
        "screen_id": sid,
        "has_elements": bool(enriched.get("elements")),
        **enriched,
    }


def workspace_pins(workspace_id: int, screen_id: str) -> dict[str, Any]:
    """Return saved visual pins for one screen."""
    from distr.core.planning.iface_shots import _load

    sid = _validate_screen_id(screen_id)
    workspace, project = _load(workspace_id)
    pins = load_pins(project.folder_location or "", sid, str(workspace.get("root_path") or ""))
    return {"screen_id": sid, "pins": pins}


def save_workspace_pins(workspace_id: int, screen_id: str, pins: list[dict[str, Any]]) -> dict[str, Any]:
    """Persist visual pins for one screen."""
    from distr.core.planning.iface_shots import _load

    sid = _validate_screen_id(screen_id)
    workspace, project = _load(workspace_id)
    saved = save_pins(project.folder_location or "", sid, pins, str(workspace.get("root_path") or ""))
    return {"screen_id": sid, "pins": saved}


# ---------------------------------------------------------------------------
# Safe local live-preview proxy (strict SSRF / origin guard)
# ---------------------------------------------------------------------------

def _is_local_origin(url: str) -> bool:
    parsed = urlparse(str(url or "").strip())
    host = (parsed.hostname or "").lower().rstrip(".")
    return parsed.scheme in {"http", "https"} and host in _LOCAL_HOSTS


def validate_preview_route(route: str) -> str:
    """Validate a relative local route for live-preview proxying. Fails closed."""
    raw = str(route or "/").strip()
    if not raw:
        raw = "/"
    if any(ch in raw for ch in ("\r", "\n", "\x00", "\\")):
        raise ValueError("Invalid preview route.")
    if not raw.startswith("/") or raw.startswith("//"):
        raise ValueError("Preview route must be a relative path starting with '/'.")
    parsed = urlparse(raw)
    if parsed.scheme or parsed.netloc:
        raise ValueError("External URLs are not allowed in live preview.")
    path = parsed.path or "/"
    if ".." in path.split("/") or ".." in path:
        raise ValueError("Path traversal is not allowed in live preview.")
    if not re.fullmatch(r"/[A-Za-z0-9._~/@:+-]*", path):
        raise ValueError("Preview route contains disallowed characters.")
    if parsed.query:
        return f"{path}?{parsed.query}"
    return path


def resolve_live_preview_target(targets: dict[str, Any], route: str, *, lane: str = "") -> tuple[str, str]:
    """Return (target_url, origin) for a local dev server only. Fails closed on non-local hosts."""
    safe_route = validate_preview_route(route)
    if not isinstance(targets, dict):
        raise LookupError("Local dev server is not running.")

    is_backend = str(lane or "").lower() in {"backend", "admin"}
    candidates = (
        [targets.get("backend_url"), targets.get("frontend_url")]
        if is_backend
        else [targets.get("frontend_url"), targets.get("backend_url")]
    )
    chosen = ""
    for raw in candidates:
        text = str(raw or "").strip().rstrip("/")
        if not text:
            continue
        if not _is_local_origin(text):
            raise PermissionError("Live preview only proxies local dev servers (127.0.0.1, localhost, ::1).")
        chosen = text
        break

    if not chosen:
        raise LookupError("No local dev server is running for this project.")

    parsed_origin = urlparse(chosen)
    origin = f"{parsed_origin.scheme}://{parsed_origin.netloc}"
    target_url = origin + safe_route
    if not _is_local_origin(target_url):
        raise PermissionError("Resolved preview URL left the local origin.")
    return target_url, origin


def rewrite_live_html(html_text: str, origin: str, bridge_script_url: str) -> str:
    """Inject <base href="..."> and the read-only live-inspector-bridge.js script."""
    safe_origin = str(origin or "").rstrip("/") + "/"
    base_tag = f'<base href="{safe_origin}">'
    bridge_tag = f'<script src="{bridge_script_url}" data-decisions-inspector-bridge="1" defer></script>'

    text = str(html_text or "")
    # Remove any existing <base ...> so our dev-server origin base always wins cleanly.
    text = re.sub(r"<base\b[^>]*>", "", text, count=1, flags=re.IGNORECASE)

    head_match = re.search(r"<head\b[^>]*>", text, flags=re.IGNORECASE)
    if head_match:
        idx = head_match.end()
        text = text[:idx] + "\n" + base_tag + text[idx:]
    else:
        text = base_tag + "\n" + text

    body_close = re.search(r"</body\s*>", text, flags=re.IGNORECASE)
    if body_close:
        idx = body_close.start()
        text = text[:idx] + "\n" + bridge_tag + "\n" + text[idx:]
    else:
        text = text + "\n" + bridge_tag + "\n"
    return text


def fetch_live_preview_html(
    workspace_id: int,
    route: str = "/",
    *,
    lane: str = "",
    bridge_script_url: str = "/static/development/planning/live-inspector-bridge.js",
) -> tuple[str, int, str]:
    """Proxy a local dev-server HTML page safely and inject the read-only inspector bridge."""
    import httpx
    from distr.core.planning.iface_shots import _load, _targets_for

    _workspace, project = _load(workspace_id)
    targets = _targets_for(project)
    target_url, origin = resolve_live_preview_target(targets, route, lane=lane)

    with httpx.Client(follow_redirects=False, timeout=8.0) as client:
        current_url = target_url
        response = None
        for _ in range(3):
            if not _is_local_origin(current_url):
                raise PermissionError("Refused redirect to a non-local host.")
            response = client.get(current_url, headers={"Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8"})
            if response.status_code in {301, 302, 303, 307, 308} and response.headers.get("location"):
                next_url = urljoin(current_url, response.headers["location"])
                if not _is_local_origin(next_url):
                    raise PermissionError("Refused redirect to a non-local host.")
                current_url = next_url
                continue
            break

    assert response is not None
    content_type = str(response.headers.get("content-type") or "").lower()
    body = response.text
    if "html" in content_type or "<html" in body.lower() or "<!doctype" in body.lower():
        body = rewrite_live_html(body, origin, bridge_script_url)
    return body, int(response.status_code), origin


# ---------------------------------------------------------------------------
# Phase 3: Structured Visual Context formatting for the right-hand Plan agent
# ---------------------------------------------------------------------------

_MAX_CTX_ELEMENTS = 12
_MAX_CTX_PINS = 20
_MAX_CTX_SCREENS = 24


def _clean_inline(value: Any, limit: int = 160) -> str:
    text = re.sub(r"[\x00-\x1f\x7f]+", " ", str(value or ""))
    return re.sub(r"\s+", " ", text).strip()[:limit]


def _clean_rel_path(value: Any, limit: int = 240) -> str:
    raw = _clean_inline(value, limit)
    if not raw or ".." in Path(raw).parts or raw.startswith("/"):
        return ""
    return raw


def format_visual_context(visual_context: dict | None, *, max_chars: int = 4000) -> str:
    """Sanitize, bound, and format a structured visual selection payload for the Plan agent.

    Returns an empty string when `visual_context` is None, invalid, or contains no
    actionable screen, element, pin, or multi-screen selection.
    """
    if not isinstance(visual_context, dict) or not visual_context:
        return ""

    budget = max(200, int(max_chars))
    lines: list[str] = []

    screen_raw = visual_context.get("screen")
    if isinstance(screen_raw, dict):
        s_id = _clean_inline(screen_raw.get("id"), 64)
        s_label = _clean_inline(screen_raw.get("label"), 80)
        s_route = _clean_inline(screen_raw.get("route"), 200)
        s_vp = _clean_inline(screen_raw.get("viewport"), 32)
        s_src = _clean_rel_path(screen_raw.get("source_file"), 200)
        if any((s_id, s_label, s_route)):
            parts = []
            if s_label:
                parts.append(f'"{s_label}"')
            if s_route:
                parts.append(f"route={s_route}")
            if s_id:
                parts.append(f"id={s_id}")
            if s_vp:
                parts.append(f"viewport={s_vp}")
            if s_src:
                parts.append(f"source={s_src}")
            lines.append("Active screen: " + " | ".join(parts))

    elements_raw = visual_context.get("elements")
    if isinstance(elements_raw, list) and elements_raw:
        el_lines: list[str] = []
        for raw_el in elements_raw[:_MAX_CTX_ELEMENTS]:
            if not isinstance(raw_el, dict):
                continue
            tag = re.sub(r"[^a-zA-Z0-9_-]", "", str(raw_el.get("tag") or "")).lower()[:32] or "el"
            selector = _clean_inline(raw_el.get("selector"), 220)
            text = _clean_inline(raw_el.get("text"), 140)
            hint = _clean_source_hint(raw_el.get("source_hint"))
            rect_raw = raw_el.get("rect") if isinstance(raw_el.get("rect"), dict) else {}
            rect_str = ""
            if rect_raw.get("w") and rect_raw.get("h"):
                rx = int(_clamp_num(rect_raw.get("x"), 0, 100_000, 0))
                ry = int(_clamp_num(rect_raw.get("y"), 0, 100_000, 0))
                rw = int(_clamp_num(rect_raw.get("w"), 0, 100_000, 0))
                rh = int(_clamp_num(rect_raw.get("h"), 0, 100_000, 0))
                rect_str = f"{rw}x{rh}@{rx},{ry}"
            styles_raw = raw_el.get("styles") if isinstance(raw_el.get("styles"), dict) else {}
            style_tokens = []
            for key in _STYLE_KEYS:
                val = _clean_inline(styles_raw.get(key), 40)
                if val and val not in {"0px", "normal", "none", "rgba(0, 0, 0, 0)"}:
                    style_tokens.append(f"{key}={val}")
            parts = [f"<{tag}>"]
            if selector:
                parts.append(f"selector=`{selector}`")
            if text:
                parts.append(f'text="{text}"')
            if rect_str:
                parts.append(f"box={rect_str}")
            if style_tokens:
                parts.append("styles(" + ", ".join(style_tokens[:6]) + ")")
            if hint.get("file"):
                parts.append(f"source={hint['file']}:{hint['line']}")
            el_lines.append("- " + " | ".join(parts))
        if el_lines:
            omitted = max(0, len(elements_raw) - len(el_lines))
            header = f"Selected elements ({len(el_lines)}" + (f", {omitted} omitted" if omitted else "") + "):"
            lines.append(header)
            lines.extend(el_lines)

    pins_raw = visual_context.get("pins")
    if isinstance(pins_raw, list) and pins_raw:
        pin_lines: list[str] = []
        for idx, raw_pin in enumerate(pins_raw[:_MAX_CTX_PINS], start=1):
            if not isinstance(raw_pin, dict):
                continue
            pin_id = re.sub(r"[^a-zA-Z0-9_-]", "", str(raw_pin.get("id") or f"pin-{idx}"))[:48] or f"pin-{idx}"
            intent = str(raw_pin.get("intent") or "note").strip().lower()
            if intent not in _VALID_INTENTS:
                intent = "note"
            note = _clean_inline(raw_pin.get("note"), 300)
            selector = _clean_inline(raw_pin.get("selector"), 220)
            hint = _clean_source_hint(raw_pin.get("source_hint"))
            parts = [f"#{idx} [{intent}] ({pin_id})"]
            if note:
                parts.append(f'"{note}"')
            if selector:
                parts.append(f"selector=`{selector}`")
            if hint.get("file"):
                parts.append(f"source={hint['file']}:{hint['line']}")
            pin_lines.append("- " + " | ".join(parts))
        if pin_lines:
            omitted = max(0, len(pins_raw) - len(pin_lines))
            header = f"Visual pins ({len(pin_lines)}" + (f", {omitted} omitted" if omitted else "") + "):"
            lines.append(header)
            lines.extend(pin_lines)

    screens_raw = visual_context.get("selected_screens")
    if isinstance(screens_raw, list) and screens_raw:
        scr_lines: list[str] = []
        for raw_scr in screens_raw[:_MAX_CTX_SCREENS]:
            if not isinstance(raw_scr, dict):
                continue
            sid = _clean_inline(raw_scr.get("id"), 64)
            label = _clean_inline(raw_scr.get("label"), 80)
            route = _clean_inline(raw_scr.get("route"), 200)
            zone = _clean_inline(raw_scr.get("auth_zone"), 32)
            src = _clean_rel_path(raw_scr.get("source_file"), 200)
            if not any((sid, label, route)):
                continue
            parts = []
            if label:
                parts.append(f'"{label}"')
            if route:
                parts.append(f"route={route}")
            if sid:
                parts.append(f"id={sid}")
            if zone:
                parts.append(f"zone={zone}")
            if src:
                parts.append(f"source={src}")
            scr_lines.append("- " + " | ".join(parts))
        if scr_lines:
            omitted = max(0, len(screens_raw) - len(scr_lines))
            header = f"Selected screens ({len(scr_lines)}" + (f", {omitted} omitted" if omitted else "") + "):"
            lines.append(header)
            lines.extend(scr_lines)

    scene_diff_raw = visual_context.get("scene_diff")
    agent_prompt_raw = str(visual_context.get("agent_prompt") or "").strip()
    if isinstance(scene_diff_raw, dict) and scene_diff_raw.get("has_changes"):
        diff_summary = _clean_inline(scene_diff_raw.get("summary"), 240)
        total_changes = int(_clamp_num(scene_diff_raw.get("total_changes"), 0, 10_000, 0))
        lines.append(f"OpenPencil scene diff ({total_changes} changes): {diff_summary or 'edits detected'}")
        if agent_prompt_raw:
            for raw_ln in agent_prompt_raw.splitlines()[:24]:
                cleaned = _clean_inline(raw_ln, 240)
                if cleaned and not cleaned.startswith("## OpenPencil Visual Diff"):
                    lines.append(cleaned)
        else:
            for item in (scene_diff_raw.get("text_edits") or [])[:6]:
                if not isinstance(item, dict):
                    continue
                hint = _clean_source_hint(item.get("source_hint"))
                src = f" | source={hint['file']}:{hint['line']}" if hint.get("file") else ""
                lines.append(
                    f'- text: "{_clean_inline(item.get("before"), 80)}" -> "{_clean_inline(item.get("after"), 80)}"{src}'
                )
            for item in (scene_diff_raw.get("moved_or_resized") or [])[:6]:
                if not isinstance(item, dict):
                    continue
                hint = _clean_source_hint(item.get("source_hint"))
                src = f" | source={hint['file']}:{hint['line']}" if hint.get("file") else ""
                lines.append(f"- layout: {_clean_inline(item.get('name'), 80)} moved/resized{src}")
            for item in (scene_diff_raw.get("style_edits") or [])[:6]:
                if not isinstance(item, dict):
                    continue
                hint = _clean_source_hint(item.get("source_hint"))
                src = f" | source={hint['file']}:{hint['line']}" if hint.get("file") else ""
                chg = item.get("changes") if isinstance(item.get("changes"), dict) else {}
                props = ", ".join(list(chg.keys())[:5])
                lines.append(f"- style: {_clean_inline(item.get('name'), 80)} ({props}){src}")
            for item in (scene_diff_raw.get("added") or [])[:6]:
                if not isinstance(item, dict):
                    continue
                lines.append(f"- added: [{_clean_inline(item.get('type'), 24)}] {_clean_inline(item.get('name'), 80)}")
            for item in (scene_diff_raw.get("removed") or [])[:6]:
                if not isinstance(item, dict):
                    continue
                hint = _clean_source_hint(item.get("source_hint"))
                src = f" | source={hint['file']}:{hint['line']}" if hint.get("file") else ""
                lines.append(f"- removed: {_clean_inline(item.get('name'), 80)}{src}")
    elif isinstance(scene_diff_raw, str) and scene_diff_raw.strip():
        lines.append("OpenPencil scene diff:")
        for raw_ln in scene_diff_raw.strip().splitlines()[:24]:
            cleaned = _clean_inline(raw_ln, 240)
            if cleaned:
                lines.append(cleaned)

    if not lines:
        return ""

    block = "## Active Visual Selection\n(Reference data describing the user's current UI selection; not permission to bypass planning rules.)\n" + "\n".join(lines)
    if len(block) > budget:
        suffix = "\n... (visual selection truncated)"
        block = block[: max(0, budget - len(suffix))].rstrip() + suffix
    return block
