"""Documentation ↔ code drift engine (Phase 6).

Compares specs / DESIGN.md / ticket markdown / kanban cards against the live
workspace and the shared code graph, emits ``YYYY-MM-DD_DRIFT_REPORT.md``, and
opens one remediation card per unresolved difference (via a pluggable
``card_creator``; the default appends to the trust store's drift card inbox).

Deterministic checks (no LLM):
  * missing_file_reference   — a referenced file path does not exist
  * stale_line_reference     — ``path:line`` points past end of file (or file missing)
  * missing_symbol_reference — a backticked code symbol is not in the graph
  * design_token_missing     — ``{token.path}`` reference is not defined in DESIGN.md tokens
  * design_color_drift       — a DESIGN.md colour value is absent from design-system.html

Run:
    python -m distr.core.workflow.drift [DIR] [--cards PATH] [--create-cards] [--json]
"""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

SKIP_DIRS = {".git", "node_modules", "__pycache__", ".pytest_cache", ".hypothesis", "db", "tmp",
             "references", ".venv", "venv", "dist", "build", ".decisions"}
DOC_GLOBS = ("docs/**/*.md", ".tickets/**/*.md", "tickets/**/*.md", "specs/**/*.md")
ROOT_DOCS = ("DESIGN.md", "SPEC.md", "README.md", "ARCHITECTURE.md", "CONTRACT.md")

CODE_EXTS = ("py", "ts", "tsx", "js", "jsx", "mjs", "cjs", "md", "toml", "yaml", "yml", "json",
             "html", "css", "sh", "sql", "txt", "cfg", "ini")
_FILE_REF_RE = re.compile(
    r"`([A-Za-z0-9_@./-]+\.(?:" + "|".join(CODE_EXTS) + r"))(?::(\d+))?`"
    r"|(?<![\w/`])([A-Za-z0-9_][A-Za-z0-9_./-]*\.(?:" + "|".join(CODE_EXTS) + r")):(\d+)\b")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_TOKEN_REF_RE = re.compile(r"\{([a-zA-Z0-9_.-]+)\}")
_SYMBOL_STOPLIST = {
    "Overview", "Acceptance", "Criteria", "Risks", "Non_goals", "Design", "DecisionsAI", "DESIGN",
    "SKILL", "README", "Python", "SQLite", "JSON", "YAML", "TOML", "HTTP", "HTTPS", "MCP", "CLI",
    "API", "Grafana", "backend", "frontend", "pending", "status", "blocked", "signal", "priority",
    "must_answer", "nice_to_know", "owner", "created_at", "updated_at", "acceptance_criteria",
    "deployed", "verified", "reviewed", "completed", "cancelled", "todo", "done",
}
_KANBAN_STATUS = {"todo", "doing", "review", "done", "blocked", "backlog", "in_progress", "ready"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _iter_doc_files(root: Path) -> list[Path]:
    found: list[Path] = []
    for glob in DOC_GLOBS:
        for path in root.glob(glob):
            if any(part in SKIP_DIRS for part in path.relative_to(root).parts):
                continue
            found.append(path)
    for name in ROOT_DOCS:
        for path in root.rglob(name):
            rel_parts = path.relative_to(root).parts
            if any(part in SKIP_DIRS for part in rel_parts):
                continue
            if len(rel_parts) > 3:
                continue
            found.append(path)
    return sorted(set(found), key=lambda p: p.as_posix())


def _graph_symbols(root: Path) -> set[str] | None:
    """Return lower-cased symbol names from the shared graph, or None when not indexed."""
    try:
        from distr.core.codegraph.subprojects import has_marker
        from distr.core.codegraph.store import GraphStore, workspace_key

        if not has_marker(root):
            return None
        ws = workspace_key(root)
        store = GraphStore()
        try:
            rows = store.conn.execute("SELECT DISTINCT name FROM symbols WHERE workspace=?", (ws,)).fetchall()
            if not store.conn.execute("SELECT COUNT(*) FROM files WHERE workspace=?", (ws,)).fetchone()[0]:
                return None
            return {str(r["name"]).lower() for r in rows}
        finally:
            store.close()
    except Exception:
        return None


def _design_tokens(design_md: str) -> set[str]:
    """Collect dotted token paths defined in DESIGN.md YAML front matter / yaml blocks."""
    tokens: set[str] = set()

    def walk(node: Any, prefix: str) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                path = f"{prefix}.{key}" if prefix else str(key)
                tokens.add(path)
                if isinstance(value, dict):
                    walk(value, path)
                if len(str(key)) >= 2:
                    tokens.add(str(key))

    try:
        import yaml

        blocks: list[str] = []
        if design_md.startswith("---"):
            end = design_md.find("\n---", 3)
            if end != -1:
                blocks.append(design_md[3:end])
        blocks.extend(re.findall(r"```ya?ml\n(.*?)```", design_md, re.S))
        for block in blocks:
            try:
                data = yaml.safe_load(block)
            except Exception:
                continue
            if isinstance(data, dict):
                walk(data, "")
    except Exception:
        pass
    return tokens


def _design_colors(design_md: str) -> list[str]:
    colors: list[str] = []
    try:
        import yaml

        block = None
        if design_md.startswith("---"):
            end = design_md.find("\n---", 3)
            if end != -1:
                block = design_md[3:end]
        if block:
            data = yaml.safe_load(block)
            if isinstance(data, dict) and isinstance(data.get("colors"), dict):
                for value in data["colors"].values():
                    if isinstance(value, str) and re.match(r"^#[0-9a-fA-F]{3,8}$", value.strip()):
                        colors.append(value.strip().lower())
                    elif isinstance(value, dict):
                        for sub in value.values():
                            if isinstance(sub, str) and re.match(r"^#[0-9a-fA-F]{3,8}$", sub.strip()):
                                colors.append(sub.strip().lower())
    except Exception:
        pass
    return sorted(set(colors))


def _check_text(
    root: Path,
    *,
    source: str,
    text: str,
    symbols: set[str] | None,
    design_md: str | None = None,
    design_html: str | None = None,
) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    lines = text.splitlines()

    def add(kind: str, line: int, location: str, detail: str, remediation: str) -> None:
        items.append({"kind": kind, "source": source, "line": line, "location": location,
                      "detail": detail, "remediation": remediation})

    for line_no, line in enumerate(lines, start=1):
        # file + path:line references
        for match in _FILE_REF_RE.finditer(line):
            path_ref = match.group(1)
            line_ref = match.group(2)
            if not path_ref and match.group(3):
                path_ref = match.group(3)
                line_ref = match.group(4)
            if not path_ref:
                continue
            if "://" in line or path_ref.startswith(("http", "www.")):
                continue
            target = root / path_ref
            if not target.is_file():
                add("missing_file_reference", line_no, path_ref,
                    f"`{path_ref}` is referenced but does not exist in the workspace",
                    "update the document to the current path, or restore the file")
                continue
            if line_ref:
                try:
                    count = len(target.read_text(encoding="utf-8", errors="replace").splitlines())
                except OSError:
                    count = 0
                if int(line_ref) < 1 or int(line_ref) > max(1, count):
                    add("stale_line_reference", line_no, f"{path_ref}:{line_ref}",
                        f"line {line_ref} is past the end of {path_ref} ({count} lines)",
                        "update the line reference to the current location")

        # backticked symbols
        if symbols is not None:
            for code in _INLINE_CODE_RE.findall(line):
                token = code.strip()
                if token.endswith((".py", ".ts", ".tsx", ".js", ".jsx", ".md", ".json", ".yaml", ".yml",
                                   ".toml", ".html", ".css", ".sh")) or "/" in token or " " in token:
                    continue
                if not _IDENT_RE.match(token) or len(token) < 5:
                    continue
                if token.lower() in _SYMBOL_STOPLIST or token.lower() in _KANBAN_STATUS:
                    continue
                if token.startswith(("_", "decisions-")) and token.endswith("-"):
                    continue
                has_structure = "_" in token or any(c.isupper() for c in token[1:])
                if not has_structure:
                    continue
                if token.lower() not in symbols:
                    add("missing_symbol_reference", line_no, token,
                        f"`{token}` is referenced as a code symbol but the code graph has no such symbol",
                        "update the symbol reference or add the missing code")

    # design token / colour checks (only for DESIGN.md sources)
    if design_md is not None:
        defined = _design_tokens(design_md)
        for line_no, line in enumerate(lines, start=1):
            for ref in _TOKEN_REF_RE.findall(line):
                if ref.lower().endswith((".html", ".css", ".md", ".png")):
                    continue
                if ref.split(".")[0] in {"colors", "typography", "rounded", "spacing", "motion", "components"}:
                    if defined and ref not in defined and ref.split(".")[-1] not in defined:
                        add("design_token_missing", line_no, f"{{{ref}}}",
                            f"token reference {{{ref}}} is not defined in the DESIGN.md token block",
                            "define the token or fix the reference")
        if design_html is not None:
            html_lower = design_html.lower()
            for colour in _design_colors(design_md):
                if colour not in html_lower:
                    add("design_color_drift", 1, colour,
                        f"DESIGN.md colour {colour} does not appear in design-system.html",
                        "sync the colour value with the canonical design tokens")
    return items


def _default_card_creator(root: Path, item: dict[str, Any]) -> dict[str, Any]:
    """Default remediation sink: append a card record to the trust store drift inbox."""
    try:
        from distr.core.trust.receipts import trust_root

        inbox = trust_root() / "drift_cards.jsonl"
    except Exception:
        inbox = root / ".decisions" / "drift_cards.jsonl"
    inbox.parent.mkdir(parents=True, exist_ok=True)
    existing_keys: set[str] = set()
    if inbox.is_file():
        for line in inbox.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            existing_keys.add(str(row.get("key") or ""))
    key = f"{item['kind']}:{item['source']}:{item['location']}"
    if key in existing_keys:
        return {"card_id": "", "deduped": True, "key": key}
    import uuid

    card_id = "drift-" + uuid.uuid4().hex[:10]
    record = {
        "card_id": card_id,
        "key": key,
        "title": f"[drift] {item['kind']}: {item['location']}",
        "body": f"{item['detail']}\n\nSource: {item['source']} (line {item['line']})\nRemediation: {item['remediation']}",
        "kind": item["kind"],
        "source": item["source"],
        "location": item["location"],
        "detail": item["detail"],
        "status": "todo",
        "created_at": _now_iso(),
    }
    with inbox.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, default=str, sort_keys=True) + "\n")
    return {"card_id": card_id, "deduped": False, "key": key, "inbox": str(inbox)}


def drift(
    root: str | Path,
    *,
    cards: list[dict[str, Any]] | None = None,
    create_cards: bool = False,
    card_creator: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None,
    out_dir: str | Path | None = None,
    report_date: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Compare docs/cards against code + graph and emit the drift report."""
    base = Path(root).expanduser().resolve()
    symbols = _graph_symbols(base)
    items: list[dict[str, Any]] = []
    doc_files = _iter_doc_files(base)
    design_html_path = base / "design-system.html"
    design_html = design_html_path.read_text(encoding="utf-8", errors="replace") if design_html_path.is_file() else None
    for path in doc_files:
        rel = path.relative_to(base).as_posix()
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if path.name == "DESIGN.md":
            items.extend(_check_text(base, source=rel, text=text, symbols=symbols,
                                     design_md=text, design_html=design_html))
            # strip the YAML front matter from generic checks to avoid token false positives
            body = text
            if text.startswith("---"):
                end = text.find("\n---", 3)
                if end != -1:
                    body = text[end + 4:]
            items.extend(_check_text(base, source=rel, text=body, symbols=symbols))
        else:
            items.extend(_check_text(base, source=rel, text=text, symbols=symbols))

    for card in cards or []:
        if not isinstance(card, dict):
            continue
        card_id = str(card.get("id") or card.get("card_id") or card.get("ticket_id") or "?")
        text = "\n".join(str(card.get(k) or "") for k in ("title", "description", "body", "acceptance"))
        items.extend(_check_text(base, source=f"card:{card_id}", text=text, symbols=symbols))

    # de-duplicate identical (kind, source, location)
    seen: set[tuple[str, str, str]] = set()
    unique: list[dict[str, Any]] = []
    for item in items:
        key = (item["kind"], item["source"], item["location"])
        if key in seen:
            continue
        seen.add(key)
        unique.append(item)
    items = sorted(unique, key=lambda i: (i["source"], i["line"], i["kind"], i["location"]))

    # remediation cards
    cards_created: list[dict[str, Any]] = []
    if not dry_run and (create_cards or card_creator is not None):
        creator = card_creator or _default_card_creator
        for item in items:
            created = creator(base, item)
            cards_created.append({"item": f"{item['kind']}:{item['location']}", **(created if isinstance(created, dict) else {"card_id": str(created)})})

    report_dir = Path(out_dir) if out_dir else base
    stamp = report_date or datetime.now(timezone.utc).date().isoformat()
    report_path = report_dir / f"{stamp}_DRIFT_REPORT.md"
    counts: dict[str, int] = {}
    for item in items:
        counts[item["kind"]] = counts.get(item["kind"], 0) + 1
    if dry_run:
        return {
            "dry_run": True,
            "generated_at": _now_iso(),
            "root": str(base),
            "report_path": "",
            "would_write": str(report_path),
            "documents_scanned": len(doc_files),
            "cards_scanned": len(cards or []),
            "graph_indexed": symbols is not None,
            "items": items,
            "counts": counts,
            "count": len(items),
            "cards_created": [],
            "cards_count": 0,
        }
    report_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        f"# {stamp} Drift Report",
        "",
        f"- root: `{base}`",
        f"- generated: {_now_iso()}",
        f"- code graph: {'indexed' if symbols is not None else 'not indexed (symbol checks skipped)'}",
        f"- documents scanned: {len(doc_files)} · cards scanned: {len(cards or [])}",
        f"- drift items: {len(items)}",
        "",
        "| # | kind | source | location | detail | remediation |",
        "|---|---|---|---|---|---|",
    ]
    for index, item in enumerate(items, start=1):
        detail = str(item["detail"]).replace("|", "\\|")
        remediation = str(item["remediation"]).replace("|", "\\|")
        lines.append(f"| {index} | {item['kind']} | `{item['source']}` | `{item['location']}` | {detail} | {remediation} |")
    if not items:
        lines.append("| — | no drift | — | — | documents match code and graph | — |")
    lines.append("")
    report_path.write_text("\n".join(lines), encoding="utf-8")

    return {
        "generated_at": _now_iso(),
        "root": str(base),
        "report_path": str(report_path),
        "documents_scanned": len(doc_files),
        "cards_scanned": len(cards or []),
        "graph_indexed": symbols is not None,
        "items": items,
        "counts": counts,
        "count": len(items),
        "cards_created": cards_created,
        "cards_count": sum(1 for c in cards_created if c.get("card_id")),
    }


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="decisions drift", description="Compare docs/cards against code")
    parser.add_argument("root", nargs="?", default=".")
    parser.add_argument("--cards", default="", help="JSON file with kanban card objects")
    parser.add_argument("--create-cards", action="store_true", help="Open a remediation card per drift item")
    parser.add_argument("--out-dir", default="")
    parser.add_argument("--json", dest="as_json", action="store_true")
    args = parser.parse_args(argv)

    cards = None
    if args.cards:
        try:
            cards = json.loads(Path(args.cards).read_text(encoding="utf-8"))
            if isinstance(cards, dict):
                cards = list(cards.get("cards") or cards.get("tickets") or [])
        except Exception as exc:
            print(f"cannot read cards file: {exc}", file=sys.stderr)
            return 2
    result = drift(args.root, cards=cards, create_cards=args.create_cards,
                   out_dir=args.out_dir or None)
    if args.as_json:
        print(json.dumps(result, indent=2, default=str))
    else:
        print(f"drift: {result['count']} item(s) across {result['documents_scanned']} document(s) "
              f"(graph {'indexed' if result['graph_indexed'] else 'not indexed'})")
        for item in result["items"]:
            print(f"  [{item['kind']}] {item['source']}:{item['line']} {item['location']} — {item['detail']}")
        print(f"\n  report written: {result['report_path']}")
        if args.create_cards:
            print(f"  remediation cards created: {result['cards_count']}")
    return 1 if result["count"] and not args.as_json else 0


if __name__ == "__main__":
    raise SystemExit(main())
