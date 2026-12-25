"""Design capture chain: HTML → DESIGN.md → exports → visual diff report (attachable to a ticket)."""

from __future__ import annotations

import hashlib
import json
import re
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .export import export_all
from .fix import fix_design_md
from .lint import lint_text
from .tokens import (
    _COLOUR_LIT_RE,
    _FONT_FAMILY_RE,
    _STUDIO_VAR_RE,
    extract_studio_tokens,
    generate_design_md,
    normalise_space,
)

_SELECTOR_BLOCK_RE = re.compile(r"([^{}]+)\{([^{}]*)\}")
_INLINE_STYLE_RE = re.compile(r'style\s*=\s*"([^"]+)"', re.I)
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)


class CaptureError(RuntimeError):
    """The capture chain could not fetch or parse its source."""


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _slug(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(value or "").lower()).strip("-") or "capture"


def fetch_html(target: str, *, timeout: float = 20.0) -> str:
    """Fetch a URL (http/https) or read a local HTML file."""
    if str(target).startswith(("http://", "https://")):
        request = urllib.request.Request(str(target), headers={
            "User-Agent": "DecisionsAI-DesignCapture/1.0 (+local agent)",
            "Accept": "text/html,application/xhtml+xml",
        })
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read(2_000_000)
                charset = response.headers.get_content_charset() or "utf-8"
                return raw.decode(charset, errors="replace")
        except Exception as exc:  # noqa: BLE001
            raise CaptureError(f"cannot fetch {target}: {exc}") from exc
    path = Path(str(target))
    if not path.is_file():
        raise CaptureError(f"local HTML source not found: {path}")
    return path.read_text(encoding="utf-8", errors="replace")


def extract_static_html(html: str, *, source_url: str = "") -> dict[str, Any]:
    """Extract colours, fonts, studio tokens and a selector fingerprint set from HTML."""
    text = str(html or "")
    studio = extract_studio_tokens(text)
    without_vars = _STUDIO_VAR_RE.sub("", text)
    colours = sorted({normalise_space(c).lower() for c in _COLOUR_LIT_RE.findall(without_vars)})
    fonts = sorted({f.split(",")[0].strip().strip("\"'") for f in _FONT_FAMILY_RE.findall(text)} - {""})
    selectors: dict[str, str] = {}
    for selector, body in _SELECTOR_BLOCK_RE.findall(text):
        sel = " ".join(selector.split())[:120]
        if not sel or sel.startswith("@"):
            continue
        normalised = re.sub(r"\s+", " ", body.strip().lower())
        selectors[sel] = hashlib.sha1(normalised.encode("utf-8")).hexdigest()[:12]
    for index, style in enumerate(_INLINE_STYLE_RE.findall(text)):
        normalised = re.sub(r"\s+", " ", style.strip().lower())
        selectors[f"inline#{index}"] = hashlib.sha1(normalised.encode("utf-8")).hexdigest()[:12]
    title_match = _TITLE_RE.search(text)
    return {
        "source_url": str(source_url or ""),
        "title": " ".join(title_match.group(1).split()) if title_match else "",
        "html_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
        "studio_tokens": studio,
        "colours": colours,
        "fonts": fonts,
        "selectors": selectors,
        "font_rule_count": len(selectors),
    }


def design_md_from_html(html: str, *, name: str = "Captured Design", source_url: str = "") -> str:
    """Generate a lint-clean DESIGN.md from HTML (normalised with safe fixes)."""
    generated = generate_design_md(html, name=name, source_url=source_url)
    fixed = fix_design_md(generated)
    return fixed["fixed_text"] if fixed["frontmatter_valid_after"] else generated


def capture_chain(target: str, *, name: str = "", out_dir: str | Path) -> dict[str, Any]:
    """Fetch/extract → DESIGN.md → lint → exports. Returns the artifacts and lint result."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    html = fetch_html(target)
    facts = extract_static_html(html, source_url=target if str(target).startswith("http") else "")
    display_name = name or facts.get("title") or _slug(str(target).rstrip("/").split("/")[-1] or "capture")
    html_path = out / f"{_slug(display_name)}.html"
    html_path.write_text(html, encoding="utf-8")
    design_text = design_md_from_html(html, name=display_name, source_url=facts.get("source_url") or str(target))
    design_path = out / "DESIGN.md"
    design_path.write_text(design_text, encoding="utf-8")
    lint = lint_text(design_text)
    exports = export_all(design_text, out / "exports") if lint["ok"] else {"files": {}, "validation": {"ok": False}}
    return {
        "source": str(target),
        "name": display_name,
        "html_path": str(html_path),
        "design_md_path": str(design_path),
        "design_text": design_text,
        "facts": facts,
        "lint": lint,
        "exports": exports,
        "ok": bool(lint["ok"] and (exports.get("validation") or {}).get("ok", False)),
    }


def visual_diff(
    before_html: str,
    after_html: str,
    *,
    label: str = "change",
    out_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Deterministic visual-contract diff between two HTML/style snapshots."""
    before = extract_static_html(before_html)
    after = extract_static_html(after_html)
    before_colours, after_colours = set(before["colours"]), set(after["colours"])
    before_selectors: dict[str, str] = before["selectors"]
    after_selectors: dict[str, str] = after["selectors"]
    changed_selectors = sorted(s for s in before_selectors.keys() & after_selectors.keys()
                               if before_selectors[s] != after_selectors[s])
    added_selectors = sorted(after_selectors.keys() - before_selectors.keys())
    removed_selectors = sorted(before_selectors.keys() - after_selectors.keys())
    b_tokens, a_tokens = before["studio_tokens"], after["studio_tokens"]
    added_tokens = {k: a_tokens[k] for k in a_tokens.keys() - b_tokens.keys()}
    removed_tokens = {k: b_tokens[k] for k in b_tokens.keys() - a_tokens.keys()}
    changed_tokens = {k: {"before": b_tokens[k], "after": a_tokens[k]}
                      for k in b_tokens.keys() & a_tokens.keys() if b_tokens[k] != a_tokens[k]}
    before_all = set(before_selectors.values()) | before_colours | {f"{k}={v}" for k, v in b_tokens.items()}
    after_all = set(after_selectors.values()) | after_colours | {f"{k}={v}" for k, v in a_tokens.items()}
    union = before_all | after_all
    similarity = round(len(before_all & after_all) / len(union), 4) if union else 1.0
    report = {
        "label": label,
        "generated_at": _now(),
        "similarity": similarity,
        "colours_added": sorted(after_colours - before_colours),
        "colours_removed": sorted(before_colours - after_colours),
        "added_selectors": added_selectors[:40],
        "removed_selectors": removed_selectors[:40],
        "changed_selectors": changed_selectors[:40],
        "added_tokens": added_tokens,
        "removed_tokens": removed_tokens,
        "changed_tokens": changed_tokens,
        "before_sha256": before["html_sha256"],
        "after_sha256": after["html_sha256"],
    }
    report_path = ""
    if out_dir is not None:
        directory = Path(out_dir)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"visual_diff_{_slug(label)}.md"
        lines = [
            f"# Visual diff — {label}",
            "",
            f"- generated: {report['generated_at']}",
            f"- similarity: {similarity:.4f}",
            f"- before sha256: `{report['before_sha256'][:16]}` · after sha256: `{report['after_sha256'][:16]}`",
            "",
            "## Token changes",
            "",
        ]
        if changed_tokens:
            lines += [f"- `{k}`: {v['before']} → {v['after']}" for k, v in changed_tokens.items()]
        if added_tokens:
            lines += [f"- added `{k}`: {v}" for k, v in added_tokens.items()]
        if removed_tokens:
            lines += [f"- removed `{k}`: {v}" for k, v in removed_tokens.items()]
        if not (changed_tokens or added_tokens or removed_tokens):
            lines.append("- no token changes")
        lines += ["", "## Colour changes", ""]
        lines += [f"- added: {c}" for c in report["colours_added"]]
        lines += [f"- removed: {c}" for c in report["colours_removed"]]
        if not (report["colours_added"] or report["colours_removed"]):
            lines.append("- no colour changes")
        lines += ["", f"## Selectors: +{len(added_selectors)} / -{len(removed_selectors)} / ~{len(changed_selectors)}", ""]
        path.write_text("\n".join(lines), encoding="utf-8")
        report_path = str(path)
        (directory / f"visual_diff_{_slug(label)}.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    report["report_path"] = report_path
    return report


def attach_visual_diff(ticket_id: str, report_path: str | Path, *, note: str = "") -> dict[str, Any]:
    """Attach a visual-diff report to a ticket (attachment record + trust receipt)."""
    path = Path(report_path)
    if not path.is_file():
        raise FileNotFoundError(f"visual diff report not found: {path}")
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    record = {
        "ticket_id": str(ticket_id),
        "report_path": str(path),
        "report_sha256": sha,
        "note": str(note or ""),
        "attached_at": _now(),
    }
    try:
        from distr.core.trust.receipts import trust_root

        inbox = trust_root() / "visual_diff_attachments.jsonl"
    except Exception:
        inbox = path.parent / "visual_diff_attachments.jsonl"
    inbox.parent.mkdir(parents=True, exist_ok=True)
    with inbox.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")
    receipt_id = ""
    try:
        from distr.core.trust.receipts import append_receipt

        row = append_receipt("visual_diff_attached", {
            "ticket_id": str(ticket_id), "report_path": str(path), "report_sha256": sha, "note": str(note or ""),
        })
        receipt_id = str((row or {}).get("receipt_id") or "")
    except Exception:
        receipt_id = ""
    record["receipt_id"] = receipt_id
    record["inbox"] = str(inbox)
    return record


def load_attachments(ticket_id: str | None = None) -> list[dict[str, Any]]:
    try:
        from distr.core.trust.receipts import trust_root

        inbox = trust_root() / "visual_diff_attachments.jsonl"
    except Exception:
        return []
    if not inbox.is_file():
        return []
    rows = []
    for line in inbox.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and (ticket_id is None or str(row.get("ticket_id")) == str(ticket_id)):
            rows.append(row)
    return rows
