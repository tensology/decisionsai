"""How closely a generated page matches the real one.

Two reads of each page (headless Firefox, same viewports), reported separately so a good number on one cannot hide a bad one:

- ``boxes``      overlap of where content sits (text, images, fields, buttons, filled bars) on a 20px grid, from the
                 computed boxes of both pages. This is the layout score.
- ``structure``  correlation of blurred greyscale thumbnails of the two screenshots: whole-page tone and composition.
- ``height``     the shorter page's height over the taller one's.
- ``ink``        overlap of where the two screenshots have ink (anything off the page's own background) on the same
                 grid; ``ink_near`` allows 20px of slack and is reported only. It is the one measure that also works on a stencil.
- ``colour``     mean colour distance on a coarse grid. Reported, not part of ``layout``: colour belongs to the base template.

``layout`` = mean(boxes, ink, structure, height); for a drawn stencil, mean(ink, structure, height). All values are 0..1.

Opt-in layout-only scoring measures DOM box overlap without reading images.
Structure-only scoring reports the screenshot composition metric by itself.
Use this module as a command with a capture directory to report all three.
"""
from __future__ import annotations

from typing import Any

import numpy as np
from PIL import Image, ImageFilter

CELL = 20


def _content_boxes(read: dict[str, Any], stencil: bool = False) -> list[tuple[float, float, float, float]]:
    """Where content sits. In a drawn stencil the content is the grey bars and crossed boxes (``<i>`` and gradient fills)."""
    out = []
    for r in (read or {}).get("records") or []:
        x, y, w, h = r.get("r") or (0, 0, 0, 0)
        if w < 4 or h < 4 or r.get("t") == "body":
            continue
        if stencil:
            if r.get("t") == "i" or r.get("bi") or r.get("it") or (r.get("t") == "button"):
                out.append((x, y, w, h))
            continue
        leaf = r.get("tb") or r.get("media") or r.get("it") or (r.get("t") in ("button", "a") and r.get("bg"))
        bar = r.get("bg") and w >= 200 and 8 <= h <= 400 and r.get("t") in ("header", "nav", "footer", "section", "div", "main", "aside")
        if leaf or bar:
            out.append((x, y, w, h))
    return out


def _mask(boxes, width: int, height: int):
    cols, rows = max(1, int(np.ceil(width / CELL))), max(1, int(np.ceil(height / CELL)))
    mask = np.zeros((rows, cols), dtype=bool)
    for x, y, w, h in boxes:
        x0, x1 = int(max(0, x) // CELL), int(min(width, x + w) // CELL) + 1
        y0, y1 = int(max(0, y) // CELL), int(min(height, y + h) // CELL) + 1
        mask[y0:y1, x0:x1] = True
    return mask


def boxes_score(real: dict[str, Any], made: dict[str, Any], stencil: bool = False) -> float:
    width = int(max(real.get("pw") or real.get("vw") or 1, made.get("pw") or made.get("vw") or 1))
    height = int(max(real.get("ph") or 1, made.get("ph") or 1))
    a, b = _mask(_content_boxes(real), width, height), _mask(_content_boxes(made, stencil), width, height)
    union = (a | b).sum()
    return float((a & b).sum() / union) if union else 0.0


def _thumb(path: str, width: int = 48) -> np.ndarray:
    image = Image.open(path).convert("L")
    scale = width / image.width
    image = image.filter(ImageFilter.GaussianBlur(radius=max(2, image.width / 160))).resize((width, max(1, int(image.height * scale))), Image.BILINEAR)
    return np.asarray(image, dtype=np.float32)


def _dark(read: dict[str, Any] | None) -> bool | None:
    """Whether the page's own background is dark, from the probe's page colour."""
    bg = (read or {}).get("bg")
    if isinstance(bg, (list, tuple)) and len(bg) >= 3 and (len(bg) < 4 or (bg[3] or 0) > 0.5):
        return (0.2126 * bg[0] + 0.7152 * bg[1] + 0.0722 * bg[2]) < 110
    return None


def structure_score(real_png: str, made_png: str, real_dark: bool | None = None, made_dark: bool | None = None) -> float:
    a, b = _thumb(real_png), _thumb(made_png)
    if a.shape[0] != b.shape[0]:                 # a taller or shorter page is scored by ``height``; here compare composition
        rows_n = min(a.shape[0], b.shape[0])
        pick = lambda m: m[np.linspace(0, m.shape[0] - 1, rows_n).round().astype(int)]
        a, b = pick(a), pick(b)
    rows = a.shape[0]
    real_dark = bool(np.median(a) < 110) if real_dark is None else real_dark
    made_dark = bool(np.median(b) < 110) if made_dark is None else made_dark
    if real_dark != made_dark:                   # one page is dark and the other light: compare composition, not polarity
        a, b = (255 - a, b) if real_dark else (a, 255 - b)
    if rows < 2 or a.std() < 1e-6 or b.std() < 1e-6:
        return 0.0
    return float(max(0.0, np.corrcoef(a.ravel(), b.ravel())[0, 1]))


def colour_score(real_png: str, made_png: str) -> float:
    def grid(path):
        image = Image.open(path).convert("RGB")
        return np.asarray(image.resize((24, max(1, int(image.height * 24 / image.width))), Image.BOX), dtype=np.float32)

    a, b = grid(real_png), grid(made_png)
    rows = min(a.shape[0], b.shape[0])
    return float(max(0.0, 1 - np.abs(a[:rows] - b[:rows]).mean() / 255 * 2))


def _ink(path: str):
    """Which 20px cells of a screenshot hold something: a cell whose tones vary (text, a bar, a border, a picture)
    or a flat fill unlike the page's usual tone (a dark bar, a button)."""
    gray = np.asarray(Image.open(path).convert("L"), dtype=np.int16)
    rows, cols = gray.shape[0] // CELL, gray.shape[1] // CELL
    if not rows or not cols:
        return np.zeros((1, 1), dtype=bool)
    cells = gray[: rows * CELL, : cols * CELL].reshape(rows, CELL, cols, CELL)
    spread = cells.max(axis=(1, 3)) - cells.min(axis=(1, 3))
    level = cells.mean(axis=(1, 3))
    return (spread > 24) | (np.abs(level - np.median(level)) > 40)      # edges and text, and fills unlike the page's usual tone


def _grow(mask):
    out = mask.copy()
    out[1:] |= mask[:-1]; out[:-1] |= mask[1:]; out[:, 1:] |= mask[:, :-1]; out[:, :-1] |= mask[:, 1:]
    return out


def ink_score(real_png: str, made_png: str) -> tuple[float, float]:
    """Overlap of where each screenshot has ink: strict, and allowing one cell (20px) of slack. Works on a stencil and a render alike."""
    a, b = _ink(real_png), _ink(made_png)
    rows, cols = min(a.shape[0], b.shape[0]), min(a.shape[1], b.shape[1])
    a, b = a[:rows, :cols], b[:rows, :cols]
    union = (a | b).sum()
    strict = float((a & b).sum() / union) if union else 0.0
    near = float(((a & _grow(b)).sum() + (b & _grow(a)).sum()) / max(1, a.sum() + b.sum()))
    return strict, near


def score(
    real_read: dict[str, Any], made_read: dict[str, Any], real_png: str, made_png: str,
    stencil: bool = False, *, mode: str = "combined",
) -> dict[str, float]:
    """``layout`` = mean of ``ink`` (strict), ``structure`` and ``height``, plus ``boxes`` when both sides are real DOM
    (a drawn stencil has no content elements to compare). ``ink_near`` is reported on its own, never averaged in."""
    if mode == "layout-only":
        return {"layout_only": round(boxes_score(real_read, made_read, stencil=stencil), 3)}
    if mode not in {"combined", "structure-only"}:
        raise ValueError(f"Unknown render scoring mode: {mode!r}")
    structure = structure_score(real_png, made_png, _dark(real_read), False if stencil else _dark(made_read))
    if mode == "structure-only":
        return {"structure_only": round(structure, 3)}

    boxes = None if stencil else boxes_score(real_read, made_read)
    ink, ink_near = ink_score(real_png, made_png)
    rh, mh = real_read.get("ph") or 1, made_read.get("ph") or 1
    height = float(min(rh, mh) / max(rh, mh))
    parts = [v for v in (boxes, ink, structure, height) if v is not None]
    out = {"ink": round(ink, 3), "ink_near": round(ink_near, 3), "structure": round(structure, 3), "height": round(height, 3),
           "colour": round(colour_score(real_png, made_png), 3), "layout": round(sum(parts) / len(parts), 3)}
    if boxes is not None:
        out = {"boxes": round(boxes, 3), **out}
    return out


_ACTION_ROLES = {"button", "link", "searchbox", "textbox", "combobox", "tab", "a", "input"}


def _region_iou(a: dict[str, Any], b: dict[str, Any]) -> float:
    ax1, ay1 = float(a.get("x", 0)), float(a.get("y", 0))
    ax2, ay2 = ax1 + max(0.0, float(a.get("w", a.get("width", 0)))), ay1 + max(0.0, float(a.get("h", a.get("height", 0))))
    bx1, by1 = float(b.get("x", 0)), float(b.get("y", 0))
    bx2, by2 = bx1 + max(0.0, float(b.get("w", b.get("width", 0)))), by1 + max(0.0, float(b.get("h", b.get("height", 0))))
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    area_a = max(0.0, ax2 - ax1) * max(0.0, ay2 - ay1)
    area_b = max(0.0, bx2 - bx1) * max(0.0, by2 - by1)
    union = area_a + area_b - inter
    return float(inter / union) if union > 0 else 0.0


def _region_alignment_error(a: dict[str, Any], b: dict[str, Any]) -> float:
    ax, ay = float(a.get("x", 0)), float(a.get("y", 0))
    aw, ah = float(a.get("w", a.get("width", 0))), float(a.get("h", a.get("height", 0)))
    bx, by = float(b.get("x", 0)), float(b.get("y", 0))
    bw, bh = float(b.get("w", b.get("width", 0))), float(b.get("h", b.get("height", 0)))
    return float(max(abs(ax - bx), abs(ay - by), abs((ax + aw) - (bx + bw)), abs((ay + ah) - (by + bh))))


def evaluate_compare_fidelity(
    reference_regions: list[dict[str, Any]],
    candidate_regions: list[dict[str, Any]],
    *,
    width: int,
    role: str = "",
    state: str = "",
    scroll_y: int = 0,
    identity_ok: bool = True,
    candidate_meta: dict[str, Any] | None = None,
    min_region_pass_ratio: float = 0.90,
    min_region_overlap: float = 0.85,
    max_median_error_px: float = 8.0,
) -> dict[str, Any]:
    """Enforce Compare thresholds (>=90% regions at >=0.85 IoU, <=8px median error) and hard fails."""
    hard_failures: list[str] = []
    meta = candidate_meta if isinstance(candidate_meta, dict) else {}
    if not identity_ok:
        hard_failures.append("wrong_identity")
    if meta:
        if meta.get("width") is not None and int(meta["width"]) != int(width):
            hard_failures.append("wrong_identity:width_mismatch")
        if role and meta.get("role") and str(meta["role"]) != str(role):
            hard_failures.append("wrong_identity:role_mismatch")
        if state and meta.get("state") and str(meta["state"]) != str(state):
            hard_failures.append("wrong_identity:state_mismatch")
        if meta.get("scroll_y") is not None and int(meta["scroll_y"]) != int(scroll_y):
            hard_failures.append("wrong_identity:scroll_mismatch")

    cand_by_id = {str(r.get("id") or ""): r for r in candidate_regions if isinstance(r, dict) and r.get("id")}
    overlaps: list[float] = []
    errors: list[float] = []
    worst_overlap = 1.0
    worst_error = 0.0
    worst_region_id = ""

    for ref in reference_regions:
        rid = str(ref.get("id") or "")
        cand = cand_by_id.get(rid)
        is_action = (
            bool(ref.get("action"))
            or str(ref.get("role") or "").lower() in _ACTION_ROLES
            or str(ref.get("tag") or "").lower() in _ACTION_ROLES
        )
        if cand is None:
            overlaps.append(0.0)
            errors.append(float(width))
            if 0.0 < worst_overlap:
                worst_overlap = 0.0
                worst_region_id = rid
            if float(width) > worst_error:
                worst_error = float(width)
            if is_action:
                hard_failures.append(f"missing_action:{rid}")
            continue

        iou = _region_iou(ref, cand)
        err = _region_alignment_error(ref, cand)
        overlaps.append(iou)
        errors.append(err)
        if iou < worst_overlap:
            worst_overlap = iou
            worst_region_id = rid
        if err > worst_error:
            worst_error = err

        ref_label = str(ref.get("label") or "").strip()
        cand_label = str(cand.get("label") or "").strip()
        if ref_label and (not cand_label or cand_label.lower() != ref_label.lower()):
            hard_failures.append(f"misleading_label:{rid}")

        cx = float(cand.get("x", 0))
        cw = float(cand.get("w", cand.get("width", 0)))
        if cand.get("clipped") is True or cx < -1.0 or (cx + cw) > float(width) + 1.0:
            hard_failures.append(f"clipping:{rid}")

    total = len(reference_regions)
    pass_count = sum(1 for v in overlaps if v >= min_region_overlap)
    pass_ratio = float(pass_count / total) if total else 0.0
    median_error = float(np.median(errors)) if errors else float(width)
    passed = (
        total > 0
        and pass_ratio >= min_region_pass_ratio
        and median_error <= max_median_error_px
        and not hard_failures
    )
    return {
        "passed": passed,
        "width": int(width),
        "role": role,
        "state": state,
        "scroll_y": int(scroll_y),
        "region_count": total,
        "pass_region_ratio": round(pass_ratio, 4),
        "median_alignment_error_px": round(median_error, 2),
        "worst_overlap": round(worst_overlap, 4),
        "worst_alignment_error_px": round(worst_error, 2),
        "worst_region_id": worst_region_id,
        "hard_failures": hard_failures,
    }


def summarize_compare_runs(runs: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate repeated Compare runs per width and record worst results."""
    by_width: dict[int, list[dict[str, Any]]] = {}
    for run in runs:
        by_width.setdefault(int(run["width"]), []).append(run)
    per_width: dict[int, dict[str, Any]] = {}
    for width, group in sorted(by_width.items()):
        per_width[width] = {
            "runs": len(group),
            "all_passed": all(bool(r.get("passed")) for r in group),
            "worst_pass_region_ratio": min(float(r["pass_region_ratio"]) for r in group),
            "worst_overlap": min(float(r["worst_overlap"]) for r in group),
            "worst_median_alignment_error_px": max(float(r["median_alignment_error_px"]) for r in group),
            "worst_alignment_error_px": max(float(r["worst_alignment_error_px"]) for r in group),
            "hard_failures": [f for r in group for f in (r.get("hard_failures") or [])],
        }
    return {
        "total_runs": len(runs),
        "all_passed": all(v["all_passed"] for v in per_width.values()) if per_width else False,
        "per_width": per_width,
    }


def main() -> None:
    import argparse
    import json
    from pathlib import Path
    from statistics import mean

    parser = argparse.ArgumentParser(description="Score paired desktop captures and stencils.")
    parser.add_argument("capture_directory", type=Path, help="Directory containing real/, stencil/, and probes/")
    parser.add_argument("--page", help="Score one capture using its filename without the extension")
    args = parser.parse_args()
    root = args.capture_directory
    if args.page and (Path(args.page).name != args.page or args.page in {".", ".."}):
        parser.error("--page must be a capture name")

    real_pages = {path.stem for path in (root / "real").glob("*.png")}
    stencil_pages = {path.stem for path in (root / "stencil").glob("*.png")}
    # Underscore-prefixed renders are shared templates rather than route captures.
    pages = {args.page} if args.page else {page for page in real_pages | stencil_pages if not page.startswith("_")}
    if not pages:
        parser.error("no desktop captures found")

    def read_probe(path: Path) -> dict[str, Any]:
        saved = json.loads(path.read_text(encoding="utf-8"))
        payload = saved.get("probe", saved)
        return payload["desktop"]

    reports = {}
    components = ("layout", "ink", "ink_near", "structure", "height", "colour")
    for page in sorted(pages):
        if page not in real_pages or page not in stencil_pages:
            parser.error(f"{page}: both real and stencil screenshots are required")
        try:
            real = read_probe(root / "probes" / f"real-{page}.json")
            made = read_probe(root / "probes" / f"{page}.json")
            if not real.get("records") or not made.get("records"):
                parser.error(f"{page}: both layout probes must contain DOM records")
            real_png = str(root / "real" / f"{page}.png")
            made_png = str(root / "stencil" / f"{page}.png")
            legacy = score(real, made, real_png, made_png, stencil=True)
            layout = score(real, made, real_png, made_png, stencil=True, mode="layout-only")
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            parser.error(f"{page}: {exc}")
        reports[page] = {
            "legacy": legacy,
            "combined": mean(legacy[key] for key in components),
            **layout,
            "structure_only": legacy["structure"],
        }
    means = {key: mean(row[key] for row in reports.values())
             for key in ("combined", "layout_only", "structure_only")}
    print(json.dumps({"means": means, "pages": reports}, indent=2))


if __name__ == "__main__":
    main()
