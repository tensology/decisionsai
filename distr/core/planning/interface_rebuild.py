"""N4: Rebuild Interfaces as an overlay, never a blind overwrite.

Every generated screen carries a marker comment on the line BEFORE its `screen` line:
    # @generated scan:<key> hash:<sha8>
(`#` lines are skipped by the wire parser/validator; the marker sits above the screen so a `#|` description
run directly under the screen is untouched.) key = "overview" for the journey map, else the route URL.

On rebuild (defaults chosen, see report):
* marker present and the screen body (minus `#|` lines) still hashes to the marker -> regenerated in place
  (its `#|` description lines are kept);
* no marker, or the body was edited -> hand-made, kept verbatim (Q1: unmarked = hand-made, EXCEPT an item
  that is still at revision <= 1, i.e. untouched scan output, which is regenerated whole);
* route gone from the scan -> kept, label suffixed " (stale)", stale provenance retained (flag, never delete);
* route returns -> clear only the proven automatic flag, retaining its body and annotations;
* new routes -> appended; the trailing decisions-flow sidecar stays the last line.
Applied to soft scans AND "Scan project" (force) (Q3).
"""
from __future__ import annotations

import hashlib
import re
from typing import Any

MARKER_RE = re.compile(r"^\s*#\s*@generated\s+scan:(\S+)\s+hash:([0-9a-f]{8})\s*$")
STALE_MARKER_RE = re.compile(r"^\s*#\s*@stale\s+scan:(\S+)\s+hash:([0-9a-f]{8})\s+label:([0-9a-f]{8}|-)\s*$")
SCREEN_RE = re.compile(r"^\s*screen\b")
ROUTE_RE = re.compile(r'\broute="([^"]*)"|\broute=(\S+)')
SIDECAR_RE = re.compile(r"^\s*#\s*decisions-flow:")
STALE = " (stale)"


ID_RE = re.compile(r"\s+id=[A-Za-z][\w-]{0,63}(?=\s|$)")


def _screen_id(line: str) -> str | None:
    m = ID_RE.search(line)
    return m.group(0) if m else None


def body_hash(lines: list[str]) -> str:
    # The screen's id= (added by the node popover / carry) does not make a screen hand-made.
    lines = [ID_RE.sub("", lines[0]), *lines[1:]] if lines else lines
    body = "\n".join(l.rstrip() for l in lines if not l.lstrip().startswith("#|") and not MARKER_RE.match(l)).strip()
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:8]


def marker(key: str, lines: list[str]) -> str:
    return f"# @generated scan:{key} hash:{body_hash(lines)}"


def mark_flows(text: str) -> str:
    """Add markers to freshly built wire output (one per screen)."""
    parsed = _blocks(text)
    # Same layout as overlay() (head, blank line between screens, sidecar last) so rebuilds are byte-idempotent.
    chunks = ["\n".join(([marker(b["key"], b["lines"])] if b["key"] else []) + b["lines"]) for b in parsed["blocks"]]
    head = "\n".join(parsed["head"]).strip("\n")
    content = ((head + "\n\n") if head else "") + "\n\n".join(chunks)
    if parsed["sidecar"]:
        content += "\n" + parsed["sidecar"]
    return content.rstrip("\n") + "\n"


def _route(screen_line: str) -> str | None:
    m = ROUTE_RE.search(screen_line)
    return (m.group(1) if m and m.group(1) is not None else (m.group(2) if m else None))


def _blocks(text: str) -> dict[str, Any]:
    lines = str(text or "").split("\n")
    sidecar = None
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and SIDECAR_RE.match(lines[-1]):
        sidecar = lines.pop()
    head: list[str] = []
    blocks: list[dict[str, Any]] = []
    pending_marker = None
    pending_stale = None
    for line in lines:
        stale = STALE_MARKER_RE.match(line)
        if stale:
            pending_stale = stale
            pending_marker = None
            continue
        m = MARKER_RE.match(line)
        if m:
            pending_marker = m
            pending_stale = None
            continue
        if SCREEN_RE.match(line):
            route = _route(line)
            stripped = line.lstrip()
            key = ("overview" if stripped.startswith('screen "Overview ·') else "flow-map" if stripped.startswith('screen "Flow map ·')
                   else "base-template" if stripped.startswith('screen "Base template ·') else (route or None))
            provenance = pending_marker or pending_stale
            blocks.append({"lines": [line], "marker": pending_marker, "stale_marker": pending_stale, "key": provenance.group(1) if provenance else key})
            pending_marker = None
            pending_stale = None
            continue
        (blocks[-1]["lines"] if blocks else head).append(line)
    for b in blocks:
        while len(b["lines"]) > 1 and not b["lines"][-1].strip():
            b["lines"].pop()
    return {"head": head, "blocks": blocks, "sidecar": sidecar}


def _descriptions(lines: list[str]) -> list[str]:
    out = []
    for line in lines[1:]:
        if line.lstrip().startswith("#|"):
            out.append(line)
        else:
            break
    return out


def _with_descriptions(lines: list[str], desc: list[str]) -> list[str]:
    if not desc:
        return lines
    rest = lines[1:]
    while rest and rest[0].lstrip().startswith("#|"):
        rest = rest[1:]
    return [lines[0], *desc, *rest]


def _stale(line: str) -> str:
    if STALE in line:
        return line
    return re.sub(r'^(\s*screen\s+"[^"]*)"', lambda m: f'{m.group(1)}{STALE}"', line, count=1) if '"' in line else line


def _label_hash(line: str) -> str:
    match = re.match(r'^\s*screen\s+("(?:\\.|[^"\\])*")', line)
    return hashlib.sha256(match.group(1).encode()).hexdigest()[:8] if match else "-"


def overlay(previous: str, generated: str, *, revision: int) -> tuple[str, dict[str, Any]]:
    """Merge freshly generated (unmarked) flows into the previous content. Returns (content, summary)."""
    fresh = _blocks(generated)
    gen = {b["key"]: b for b in fresh["blocks"] if b["key"]}
    prev = _blocks(previous)
    has_markers = any(b["marker"] or b["stale_marker"] for b in prev["blocks"])
    if not prev["blocks"] or (revision <= 1 and not has_markers):
        content = mark_flows(generated)
        if prev["sidecar"]:
            content = content.rstrip("\n") + "\n" + prev["sidecar"] + "\n"
        return content, {"regenerated": len(gen), "kept": 0, "stale": 0, "added": 0, "first_rebuild": True}
    out: list[list[str]] = []
    seen: set[str] = set()
    counts = {"regenerated": 0, "kept": 0, "stale": 0, "added": 0, "restored": 0}
    kept_names: list[str] = []
    for b in prev["blocks"]:
        key = b["key"]
        untouched = bool(b["marker"]) and body_hash(b["lines"]) == b["marker"].group(2)
        if key and key in gen:
            seen.add(key)
            if b["stale_marker"]:
                stale = b["stale_marker"]
                lines = list(b["lines"])
                if stale.group(3) != "-" and _label_hash(lines[0]) == stale.group(3):
                    lines[0] = re.sub(r' \(stale\)(?=")', '', lines[0], count=1)
                # Only remove the automatic flag on this pass. Human body edits
                # made while absent remain human-owned; do not bless a new hash.
                if body_hash(lines) == stale.group(2):
                    out.append([f"# @generated scan:{key} hash:{stale.group(2)}", *lines])
                else:
                    out.append(lines)
                counts["restored"] += 1
                continue
            if untouched:
                new_lines = _with_descriptions(gen[key]["lines"], _descriptions(b["lines"]))
                sid = _screen_id(b["lines"][0])
                if sid and not _screen_id(new_lines[0]):
                    new_lines = [new_lines[0].rstrip() + sid, *new_lines[1:]]
                out.append([marker(key, gen[key]["lines"]), *new_lines])
                counts["regenerated"] += 1
                continue
            out.append(b["lines"])          # hand-made / edited: verbatim, no marker
            counts["kept"] += 1
            kept_names.append(b["lines"][0].strip()[:80])
            continue
        if untouched:                        # generated earlier, route gone now
            flagged = _stale(b["lines"][0])
            label_hash = _label_hash(flagged) if flagged != b["lines"][0] else "-"
            out.append([f"# @stale scan:{key} hash:{b['marker'].group(2)} label:{label_hash}", flagged, *b["lines"][1:]])
            counts["stale"] += 1
            continue
        if b["stale_marker"]:
            out.append([b["stale_marker"].group(0), *b["lines"]])
            counts["kept"] += 1
            kept_names.append(b["lines"][0].strip()[:80])
            continue
        out.append(b["lines"])
        counts["kept"] += 1
        kept_names.append(b["lines"][0].strip()[:80])
    for key, b in gen.items():
        if key not in seen:
            out.append([marker(key, b["lines"]), *b["lines"]])
            counts["added"] += 1
    text = "\n".join(prev["head"]).strip("\n")
    chunks = ["\n".join(lines) for lines in out]
    content = ((text + "\n\n") if text else "") + "\n\n".join(chunks) + "\n"
    if prev["sidecar"]:
        content += prev["sidecar"] + "\n"
    return content, {**counts, "first_rebuild": False, "kept_screens": kept_names[:20]}


def screen_hashes(text: str) -> dict[str, str]:
    """Current body hash for each screen, keyed by screen id= (else the scan key)."""
    out: dict[str, str] = {}
    for block in _blocks(text)["blocks"]:
        line = block["lines"][0] if block["lines"] else ""
        ident = ID_RE.search(line)
        # ID_RE matches the whole ' id=...' group; take the value.
        raw = ident.group(0) if ident else ""
        name = raw.split("=", 1)[-1].strip() if raw else (block.get("key") or "")
        if name:
            out[name] = body_hash(block["lines"])
    return out


def screen_states(text: str) -> dict[str, str]:
    """Map screen id (or scan key) to normal, changed, or deleted.

    Deleted is a stale marker or a '(stale)' label. Changed is a hand-made or
    edited screen (no current generated marker) when the document uses markers.
    When the document has no generated markers at all, pages stay normal so a
    fresh rewrite does not paint the whole map yellow.
    """
    parsed = _blocks(text)
    has_markers = any(block.get("marker") or block.get("stale_marker") for block in parsed["blocks"])
    out: dict[str, str] = {}
    for block in parsed["blocks"]:
        line = block["lines"][0] if block["lines"] else ""
        ident = ID_RE.search(line)
        raw = ident.group(0) if ident else ""
        name = raw.split("=", 1)[-1].strip() if raw else (block.get("key") or "")
        if not name:
            continue
        if block.get("stale_marker") or STALE in line:
            out[name] = "deleted"
        elif block.get("marker") and body_hash(block["lines"]) == block["marker"].group(2):
            out[name] = "normal"
        elif has_markers:
            out[name] = "changed"
        else:
            out[name] = "normal"
    return out


def partition_screens(text: str) -> dict[str, Any]:
    """Separate active screens from stale/orphan screens for clean UI quarantine."""
    parsed = _blocks(text)
    active: list[dict[str, Any]] = []
    stale: list[dict[str, Any]] = []
    for block in parsed["blocks"]:
        line = block["lines"][0] if block["lines"] else ""
        ident = ID_RE.search(line)
        raw = ident.group(0) if ident else ""
        screen_id = raw.split("=", 1)[-1].strip() if raw else ""
        label_m = re.match(r'^\s*screen\s+"([^"]*)"', line)
        label = label_m.group(1) if label_m else (screen_id or block.get("key") or "Screen")
        route = _route(line) or ""
        is_stale = bool(block.get("stale_marker") or STALE in line)
        entry = {
            "id": screen_id or (block.get("key") or ""),
            "key": block.get("key") or screen_id or route,
            "label": label,
            "route": route,
            "reality": "stale" if is_stale else "code",
            "stale": is_stale,
        }
        (stale if is_stale else active).append(entry)
    return {
        "active": active,
        "stale": stale,
        "counts": {"active": len(active), "stale": len(stale)},
    }


def prune_stale_screens(text: str, keys: list[str] | None = None) -> tuple[str, int]:
    """Remove stale screen blocks (all stale blocks, or only those matching `keys`)."""
    parsed = _blocks(text)
    wanted = set(keys) if keys is not None else None
    out: list[list[str]] = []
    pruned = 0
    for block in parsed["blocks"]:
        line = block["lines"][0] if block["lines"] else ""
        is_stale = bool(block.get("stale_marker") or STALE in line)
        ident = ID_RE.search(line)
        screen_id = ident.group(0).split("=", 1)[-1].strip() if ident else ""
        key = block.get("key") or screen_id or ""
        if is_stale and (wanted is None or key in wanted or screen_id in wanted):
            pruned += 1
            continue
        prefix: list[str] = []
        if block.get("stale_marker"):
            prefix.append(block["stale_marker"].group(0))
        elif block.get("marker"):
            prefix.append(block["marker"].group(0))
        out.append([*prefix, *block["lines"]])
    head = "\n".join(parsed["head"]).strip("\n")
    chunks = ["\n".join(lines) for lines in out]
    content = ((head + "\n\n") if head else "") + "\n\n".join(chunks)
    if parsed["sidecar"]:
        content = content.rstrip("\n") + "\n" + parsed["sidecar"]
    return (content.rstrip("\n") + "\n") if content.strip() else "", pruned


def restore_stale_screen(text: str, key: str) -> str:
    """Clear the automatic stale flag and `(stale)` label suffix for one screen."""
    parsed = _blocks(text)
    out: list[list[str]] = []
    for block in parsed["blocks"]:
        lines = list(block["lines"])
        line = lines[0] if lines else ""
        ident = ID_RE.search(line)
        screen_id = ident.group(0).split("=", 1)[-1].strip() if ident else ""
        bkey = block.get("key") or screen_id or ""
        if (bkey == key or screen_id == key) and (block.get("stale_marker") or STALE in line):
            lines[0] = re.sub(r' \(stale\)(?=")', "", lines[0], count=1)
            out.append(lines)
            continue
        prefix: list[str] = []
        if block.get("stale_marker"):
            prefix.append(block["stale_marker"].group(0))
        elif block.get("marker"):
            prefix.append(block["marker"].group(0))
        out.append([*prefix, *lines])
    head = "\n".join(parsed["head"]).strip("\n")
    chunks = ["\n".join(lines) for lines in out]
    content = ((head + "\n\n") if head else "") + "\n\n".join(chunks)
    if parsed["sidecar"]:
        content = content.rstrip("\n") + "\n" + parsed["sidecar"]
    return (content.rstrip("\n") + "\n") if content.strip() else ""


def summary_text(s: dict[str, Any]) -> str:
    summary = f"Interfaces: {s['regenerated']} regenerated, {s['added']} added, {s['kept']} kept (hand-made), {s['stale']} stale."
    return summary + (f" {s['restored']} returned routes reconciled." if s.get("restored") else "")
