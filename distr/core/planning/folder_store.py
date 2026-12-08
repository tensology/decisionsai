"""File-backed project planning store under <project>/.planning/.

Stores:
  <project>/.planning/sitemap.json       - extracted/planned sitemap + non-overlapping layout
  <project>/.planning/pages/<slug>.wire  - per-page pencil/wireframe outlines
  <project>/.planning/tickets/<slug>.md  - Markdown ticket files (exportable & importable)

A plain <project>/planning/ folder that was not migrated is still read.

No planning artifacts are written to the database; only Kanban ticket import
writes into the board's Backlog lane when explicitly requested.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any


_IGNORE_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build",
    ".next", ".pytest_cache", "backups", "recordings", "whatsapp_media",
}
_BASE_TEMPLATE_RE = re.compile(r"(^|/)(base|layout|_base|_layout|shell|head|header|footer|nav|sidebar)[^/]*\.(html|jinja2|j2|tsx|jsx)$", re.I)
_EXTENDS_RE = re.compile(r"""\{%\s*extends\s+["']([^"']+)["']\s*%\}""")
_HREF_RE = re.compile(r"""href=["'](/[^"'#?]*)["']""")
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>|<h1[^>]*>(.*?)</h1>", re.I | re.S)


def _slug(value: str) -> str:
    clean = re.sub(r"[^a-zA-Z0-9]+", "-", str(value or "page").strip().lower()).strip("-")
    return clean[:64] or "page"


def planning_dir(project_root: str | Path) -> Path:
    """Where planning files are written: <project>/.planning."""
    from distr.core.planning.files import project_plan_dir
    return project_plan_dir(project_root)


def _readable_planning_dir(project_root: str | Path) -> Path:
    from distr.core.planning.files import readable_plan_dir
    return readable_plan_dir(project_root)


def _compute_non_overlapping_layout(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Assign deterministic, non-overlapping grid coordinates grouped by section."""
    card_w, card_h = 220, 180
    gap_x, gap_y = 48, 44
    cols = 4
    groups: dict[str, list[dict[str, Any]]] = {}
    for node in nodes:
        route = str(node.get("route") or "/")
        parts = [p for p in route.split("/") if p]
        section = parts[0] if parts else "root"
        groups.setdefault(section, []).append(node)

    y_cursor = 24
    laid_out: list[dict[str, Any]] = []
    for section in sorted(groups.keys()):
        group_nodes = sorted(groups[section], key=lambda n: (str(n.get("route") or ""), str(n.get("label") or "")))
        for idx, node in enumerate(group_nodes):
            col = idx % cols
            row = idx // cols
            placed = dict(node)
            placed["section"] = section
            placed["x"] = 24 + col * (card_w + gap_x)
            placed["y"] = y_cursor + row * (card_h + gap_y)
            laid_out.append(placed)
        rows_used = (len(group_nodes) + cols - 1) // cols
        y_cursor += rows_used * (card_h + gap_y) + 40
    return laid_out


def _scan_project_ui(project_root: Path) -> dict[str, Any]:
    """Extract base templates, content pages, routes, and link relationships from disk."""
    scaffolding: list[dict[str, Any]] = []
    pages: list[dict[str, Any]] = []
    route_to_id: dict[str, str] = {}
    raw_links: list[tuple[str, str]] = []

    for path in sorted(project_root.rglob("*")):
        if not path.is_file():
            continue
        rel_parts = path.relative_to(project_root).parts
        if any(part in _IGNORE_DIRS for part in rel_parts):
            continue
        if path.suffix.lower() not in {".html", ".jinja2", ".j2"}:
            continue
        rel = str(path.relative_to(project_root)).replace("\\", "/")
        if "/tests/" in f"/{rel}" or "/planning/" in f"/{rel}":
            continue

        try:
            text = path.read_text(encoding="utf-8", errors="ignore")[:32768]
        except Exception:
            text = ""

        if _BASE_TEMPLATE_RE.search(rel):
            scaffolding.append({
                "id": f"scaffold:{_slug(rel)}",
                "kind": "base_template",
                "label": path.stem.replace("_", " ").replace("-", " ").title(),
                "path": rel,
                "template": rel,
            })
            continue

        # Derive clean route from template path
        route_rel = re.sub(r"^.*templates/", "", rel)
        route_rel = re.sub(r"(^|/)index\.html$", "", route_rel)
        route_rel = re.sub(r"\.(html|jinja2|j2)$", "", route_rel)
        route = "/" + route_rel.strip("/") if route_rel.strip("/") else "/"

        title_match = _TITLE_RE.search(text)
        raw_title = (title_match.group(1) or title_match.group(2) or "").strip() if title_match else ""
        raw_title = re.sub(r"\{\{.*?\}\}|\{%.*?%\}|<[^>]+>", "", raw_title).strip()
        label = raw_title[:60] if raw_title else path.stem.replace("_", " ").replace("-", " ").title()

        extends_match = _EXTENDS_RE.search(text)
        base_tpl = extends_match.group(1) if extends_match else ""

        node_id = f"page:{_slug(rel)}"
        route_to_id[route] = node_id
        pages.append({
            "id": node_id,
            "kind": "page",
            "label": label,
            "route": route,
            "template": rel,
            "base_template": base_tpl,
            "status": "verified",
            "change_state": "unchanged",
            "auth": "login" not in rel.lower() and "public" not in rel.lower(),
        })
        for href in _HREF_RE.findall(text):
            target = href.rstrip("/") or "/"
            if target != route:
                raw_links.append((node_id, target))

    laid_out_pages = _compute_non_overlapping_layout(pages)
    edges: list[dict[str, Any]] = []
    seen_edges: set[tuple[str, str]] = set()
    for src_id, target_route in raw_links:
        dst_id = route_to_id.get(target_route)
        if dst_id and dst_id != src_id and (src_id, dst_id) not in seen_edges:
            seen_edges.add((src_id, dst_id))
            edges.append({"from": src_id, "to": dst_id, "kind": "navigation", "label": ""})

    return {
        "version": 1,
        "project_root": str(project_root),
        "scaffolding": scaffolding,
        "nodes": laid_out_pages,
        "edges": edges,
    }


def _default_wire_for_page(node: dict[str, Any]) -> str:
    label = str(node.get("label") or "Page").replace('"', "'")
    route = str(node.get("route") or "/")
    tpl = str(node.get("template") or "")
    base = str(node.get("base_template") or "")
    change_state = str(node.get("change_state") or "unchanged")
    lines = [
        f'screen "{label}" id="{node["id"]}" route="{route}" change_state="{change_state}"',
        f"#| Template: {tpl}" if tpl else "#| Planned page",
    ]
    if base:
        lines.append(f"#| Base template: {base}")
    lines.extend([
        '  header "Navigation"',
        '  main "Primary content"',
        f'    heading "{label}"',
    ])
    return "\n".join(lines) + "\n"


def fetch_and_write_sitemap(project_root: str | Path) -> dict[str, Any]:
    """Scan the project and write <project>/planning/sitemap.json and pages/*.wire."""
    root = Path(project_root).expanduser().resolve()
    pdir = planning_dir(root)
    pages_dir = pdir / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)

    sitemap = _scan_project_ui(root)
    (pdir / "sitemap.json").write_text(json.dumps(sitemap, indent=2), encoding="utf-8")

    written_wires = 0
    for node in sitemap["nodes"]:
        wire_path = pages_dir / f"{_slug(node['id'])}.wire"
        if not wire_path.exists():
            wire_path.write_text(_default_wire_for_page(node), encoding="utf-8")
            written_wires += 1

    return {
        "success": True,
        "planning_dir": str(pdir),
        "page_count": len(sitemap["nodes"]),
        "base_template_count": len(sitemap["scaffolding"]),
        "edge_count": len(sitemap["edges"]),
        "written_wires": written_wires,
        "sitemap": sitemap,
    }


def clear_folder_sitemap(project_root: str | Path) -> dict[str, Any]:
    """Remove sitemap.json and all pages/*.wire from <project>/planning/."""
    pdir = planning_dir(project_root)
    removed = 0
    sitemap_file = pdir / "sitemap.json"
    if sitemap_file.exists():
        sitemap_file.unlink()
        removed += 1
    pages_dir = pdir / "pages"
    if pages_dir.is_dir():
        for wire in pages_dir.glob("*.wire"):
            wire.unlink()
            removed += 1
    return {"success": True, "planning_dir": str(pdir), "removed_files": removed}


def read_folder_plan(project_root: str | Path) -> dict[str, Any]:
    """Read sitemap.json, pages/*.wire, and tickets/*.md from <project>/.planning/."""
    pdir = _readable_planning_dir(project_root)
    sitemap_file = pdir / "sitemap.json"
    sitemap = json.loads(sitemap_file.read_text(encoding="utf-8")) if sitemap_file.is_file() else None
    wires = []
    if (pdir / "pages").is_dir():
        for f in sorted((pdir / "pages").glob("*.wire")):
            wires.append({"name": f.name, "path": str(f), "content": f.read_text(encoding="utf-8")})
    tickets = []
    if (pdir / "tickets").is_dir():
        for f in sorted((pdir / "tickets").glob("*.md")):
            tickets.append({"name": f.name, "path": str(f), "content": f.read_text(encoding="utf-8")})
    return {
        "planning_dir": str(pdir),
        "sitemap": sitemap,
        "wires": wires,
        "tickets": tickets,
    }


def write_markdown_tickets(project_root: str | Path, pages: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Write Markdown ticket files to <project>/planning/tickets/ for new/updating pages."""
    pdir = planning_dir(project_root)
    tdir = pdir / "tickets"
    tdir.mkdir(parents=True, exist_ok=True)

    if pages is None:
        sitemap_file = pdir / "sitemap.json"
        if not sitemap_file.is_file():
            return {"success": True, "written": [], "planning_dir": str(pdir)}
        pages = json.loads(sitemap_file.read_text(encoding="utf-8")).get("nodes", [])

    written = []
    for node in pages:
        change_state = str(node.get("changeState") or node.get("change_state") or "unchanged").lower()
        if change_state not in {"new", "updating"}:
            continue
        route = str(node.get("route") or "/")
        label = str(node.get("label") or route)
        prefix = "Build new page" if change_state == "new" else "Update page"
        title = f"{prefix}: {label}"
        slug = _slug(f"{change_state}-{route}-{label}")
        md_path = tdir / f"{slug}.md"
        md_content = (
            "---\n"
            f"title: {title}\n"
            f"route: {route}\n"
            f"change_state: {change_state}\n"
            "lane: Backlog\n"
            f"source_external_id: planning-md:{slug}\n"
            "---\n\n"
            f"# {title}\n\n"
            f"- **Route**: `{route}`\n"
            f"- **Change state**: `{change_state}`\n"
            f"- **Template**: `{node.get('template') or 'new'}`\n\n"
            "## Acceptance Criteria\n"
            "- Conforms to project tokens, `ui-ux-system`, and Chrome `modern-web-guidance`.\n"
            "- Separate List/Read, Add, and Edit pages for CRUD flows with delete confirmation pop-up and snackbars.\n"
        )
        md_path.write_text(md_content, encoding="utf-8")
        written.append({"title": title, "path": str(md_path), "change_state": change_state, "route": route})

    return {"success": True, "planning_dir": str(pdir), "written": written}


def _parse_frontmatter(md_text: str) -> tuple[dict[str, str], str]:
    meta: dict[str, str] = {}
    body = md_text
    if md_text.startswith("---\n"):
        end = md_text.find("\n---\n", 4)
        if end != -1:
            for line in md_text[4:end].splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    meta[k.strip()] = v.strip()
            body = md_text[end + 5:].strip()
    return meta, body


def discover_ticket_markdown_files(project_root: str | Path) -> list[Path]:
    """Find Markdown ticket files across .planning/tickets, planning/tickets, tickets/, .tickets/, and docs/tickets/."""
    root = Path(project_root).expanduser().resolve()
    candidates = [
        root / ".planning" / "tickets",
        root / "planning" / "tickets",
        root / "tickets",
        root / ".tickets",
        root / "docs" / "tickets",
    ]
    found: list[Path] = []
    seen: set[Path] = set()
    for folder in candidates:
        if folder.is_dir():
            for md_file in sorted(folder.glob("*.md")):
                if md_file not in seen:
                    seen.add(md_file)
                    found.append(md_file)
    return found


def import_markdown_tickets_to_board(project_root: str | Path, board_id: int, project_id: int | None = None) -> dict[str, Any]:
    """Import Markdown tickets from project ticket directories into the board's Backlog lane (deduplicated)."""
    from distr.core.db import get_session
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket

    md_files = discover_ticket_markdown_files(project_root)
    if not md_files:
        return {"success": True, "imported": [], "skipped": []}
    imported, skipped = [], []
    with get_session() as db:
        board = db.get(KanbanBoard, int(board_id))
        if not board:
            raise LookupError(f"Board {board_id} not found.")
        lanes = (
            db.query(KanbanLane)
            .filter(KanbanLane.board_id == board.id)
            .order_by(KanbanLane.position.asc(), KanbanLane.id.asc())
            .all()
        )
        backlog = next((l for l in lanes if "backlog" in str(l.name or "").lower()), lanes[0] if lanes else None)
        if not backlog:
            raise ValueError("Board has no Backlog lane.")

        for md_file in md_files:
            meta, body = _parse_frontmatter(md_file.read_text(encoding="utf-8"))
            title = meta.get("title") or md_file.stem.replace("-", " ").title()
            ext_id = meta.get("source_external_id") or f"planning-md:{md_file.stem}"
            existing = (
                db.query(KanbanTicket)
                .filter(
                    KanbanTicket.source_provider == "planning_md",
                    KanbanTicket.source_external_id == ext_id,
                    KanbanTicket.merged_into_ticket_id.is_(None),
                )
                .first()
            )
            if existing:
                skipped.append({"id": existing.id, "title": existing.title, "file": md_file.name})
                continue
            ticket = KanbanTicket(
                lane_id=backlog.id,
                linked_project_id=project_id or board.default_project_id,
                title=title[:200],
                description=body,
                source_provider="planning_md",
                source_external_id=ext_id,
            )
            db.add(ticket)
            db.flush()
            imported.append({"id": ticket.id, "title": ticket.title, "file": md_file.name})
        db.commit()

    return {"success": True, "imported": imported, "skipped": skipped}
