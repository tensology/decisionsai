"""ECC skill audit: evaluate the top-20 most-projected ECC skills for trigger accuracy.

Writes ``skills/ecc_proficiency.json`` (per-skill proficiency: verified | untested | redundant)
and an evidence report. Unverified/redundant ECC skills are excluded from generic routing
(they only route when the query explicitly names them) — the router no longer projects all 251.
"""

from __future__ import annotations

import json
import os
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[3]
PROFICIENCY_FILE = PROJECT_ROOT / "skills" / "ecc_proficiency.json"
NEGATIVE_PROBES = (
    "Send an email with Gmail",
    "Download a YouTube video transcript with yt-dlp",
    "Review this pull request before I merge it",
    "Deploy a container to Cloud Run",
    "Create a GKE cluster with node pools",
    "Query a BigQuery dataset table",
    "Generate an image with Nano Banana",
    "Capture a page design and produce DESIGN.md",
    "Check for drift between the design docs and the code",
    "Turn this ticket into a step-by-step plan",
)


def _ecc_dir() -> Path:
    return PROJECT_ROOT / "plugins" / "ecc" / "skills"


def _skill_description(skill_dir: Path) -> str:
    from distr.core.skills.registry import _frontmatter_fields

    md = skill_dir / "SKILL.md"
    if not md.is_file():
        return ""
    try:
        text = md.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    _name, description = _frontmatter_fields(text, skill_dir.name)
    return description


def select_top_projected(limit: int = 20) -> tuple[list[str], str]:
    """Pick the most-projected ECC skills: shared-root symlinks first, then ECC registry order."""
    shared = Path.home() / ".agents" / "skills"
    projected: list[str] = []
    if shared.is_dir():
        for entry in sorted(shared.iterdir(), key=lambda p: p.name):
            if entry.is_symlink():
                try:
                    target = str(entry.resolve())
                except OSError:
                    continue
                if "plugins/ecc/skills/" in target:
                    name = Path(target).name
                    if name not in projected and (_ecc_dir() / name / "SKILL.md").is_file():
                        projected.append(name)
    if len(projected) < limit:
        for skill_dir in sorted(_ecc_dir().iterdir(), key=lambda p: p.name.lower()):
            if (skill_dir / "SKILL.md").is_file() and skill_dir.name not in projected:
                projected.append(skill_dir.name)
            if len(projected) >= limit:
                break
    basis = "shared-root projections first, then ECC registry order" if projected else "ECC registry order"
    return projected[:limit], basis


def audit_ecc(*, limit: int = 20, dry_run: bool = False, write: bool = True) -> dict[str, Any]:
    from distr.core.skills.federation import conflict_report
    from distr.core.skills.router import route_skills

    selected, basis = select_top_projected(limit)
    conflicts = set(conflict_report().get("native_over_ecc") or []) | set(
        conflict_report().get("ecc_over_imported") or [])
    results: list[dict[str, Any]] = []
    for skill_id in selected:
        skill_dir = _ecc_dir() / skill_id
        description = _skill_description(skill_dir)
        words = skill_id.replace("-", " ")
        positives = [f"Help me with {words}"]
        if description:
            # use the skill's own trigger description as a realistic prompt (like our skills eval)
            positives.append(" ".join(description.split()[:24]))
        fire_hits = 0
        for prompt in positives:
            hits = route_skills(prompt, limit=5, include_unverified=True)
            if any(h.id == skill_id for h in hits[:3]):
                fire_hits += 1
        fire_accuracy = round(fire_hits / max(1, len(positives)), 4)
        false_fires = 0
        for probe in NEGATIVE_PROBES:
            hits = route_skills(probe, limit=5, include_unverified=True)
            if any(h.id == skill_id for h in hits[:3]):
                false_fires += 1
        false_fire_rate = round(false_fires / len(NEGATIVE_PROBES), 4)
        description_hit = fire_accuracy >= 0.5  # the description-derived probe is the primary positive
        if skill_id in conflicts:
            proficiency = "redundant"
        elif description_hit and false_fire_rate <= 0.2:
            proficiency = "verified"
        else:
            proficiency = "untested"
        results.append({
            "id": skill_id,
            "proficiency": proficiency,
            "fire_accuracy": fire_accuracy,
            "false_fire_rate": false_fire_rate,
            "positive_probes": len(positives),
            "negative_probes": len(NEGATIVE_PROBES),
            "conflict": skill_id in conflicts,
        })
    counts: dict[str, int] = {}
    for row in results:
        counts[row["proficiency"]] = counts.get(row["proficiency"], 0) + 1
    report = {
        "suite": "ecc_skill_audit",
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "date": date.today().isoformat(),
        "selection_basis": basis,
        "evaluated": len(results),
        "proficiency_counts": counts,
        "verified": [r["id"] for r in results if r["proficiency"] == "verified"],
        "redundant": [r["id"] for r in results if r["proficiency"] == "redundant"],
        "skills": results,
        "dry_run": bool(dry_run),
    }
    if write and not dry_run:
        PROFICIENCY_FILE.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        _write_markdown(report)
    return report


def _write_markdown(report: dict[str, Any]) -> None:
    out_dir = PROJECT_ROOT / "docs" / "release-evidence"
    out_dir.mkdir(parents=True, exist_ok=True)
    md = out_dir / f"{report['date']}-ecc-skill-audit.md"
    lines = [
        f"# ECC skill audit — {report['date']}",
        "",
        f"- selection: {report['evaluated']} most-projected ECC skills ({report['selection_basis']})",
        f"- proficiency: {report['proficiency_counts']}",
        f"- verified: {', '.join(report['verified']) or 'none'}",
        f"- redundant: {', '.join(report['redundant']) or 'none'}",
        "",
        "| skill | proficiency | fire accuracy | false-fire rate |",
        "|---|---|---|---|",
    ]
    for row in report["skills"]:
        lines.append(f"| `{row['id']}` | {row['proficiency']} | {row['fire_accuracy']:.0%} | "
                     f"{row['false_fire_rate']:.0%} |")
    lines += ["", "Unverified/redundant ECC skills are excluded from generic routing and only route when the "
              "query explicitly names them (router-driven on-demand instead of projecting all 251).", ""]
    md.write_text("\n".join(lines), encoding="utf-8")
    (out_dir / f"{report['date']}-ecc-skill-audit.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8")
