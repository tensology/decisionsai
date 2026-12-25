"""Goldfish review isolation guard (Phase 6 builds the full staged review on this).

A "goldfish review" means reviewers examine the artifact in fresh contexts that
never saw the drafting conversation. Same-context review is refused outright.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable


class IsolationError(RuntimeError):
    """Reviewers are not isolated from the drafting context."""


@dataclass(frozen=True)
class ReviewerContext:
    reviewer_id: str
    session_id: str
    reading_list: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {"reviewer_id": self.reviewer_id, "session_id": self.session_id,
                "reading_list": list(self.reading_list)}


def require_fresh_review(draft_session: str, reviewer_session: str) -> None:
    """Raise when a reviewer shares the drafting session."""
    if str(draft_session or "").strip() == str(reviewer_session or "").strip():
        raise IsolationError("reviewer shares the drafting session; a review in the same context is not a Goldfish review")


def _coerce(reviewer: Any) -> ReviewerContext:
    if isinstance(reviewer, ReviewerContext):
        return reviewer
    if isinstance(reviewer, dict):
        return ReviewerContext(
            reviewer_id=str(reviewer.get("reviewer_id") or reviewer.get("id") or ""),
            session_id=str(reviewer.get("session_id") or ""),
            reading_list=tuple(str(x) for x in (reviewer.get("reading_list") or [])),
        )
    raise IsolationError(f"unsupported reviewer context: {type(reviewer).__name__}")


def ensure_isolated_reviewers(draft_session: str, reviewers: Iterable[Any], *, min_reviewers: int = 2) -> dict[str, Any]:
    """Validate ≥2 independent fresh-context reviewers and return the isolation record."""
    translated = [_coerce(r) for r in (reviewers or [])]
    if len(translated) < min_reviewers:
        raise IsolationError(f"need at least {min_reviewers} fresh reviewers, got {len(translated)}")
    seen_sessions: set[str] = set()
    for reviewer in translated:
        if not reviewer.reviewer_id:
            raise IsolationError("reviewer is missing reviewer_id")
        if not reviewer.session_id:
            raise IsolationError(f"reviewer {reviewer.reviewer_id!r} has no session_id")
        require_fresh_review(draft_session, reviewer.session_id)
        if reviewer.session_id in seen_sessions:
            raise IsolationError(f"reviewers share session {reviewer.session_id!r}; contexts are not independent")
        seen_sessions.add(reviewer.session_id)
    lists = [tuple(r.reading_list) for r in translated if r.reading_list]
    if len(lists) >= 2 and len(set(lists)) != len(lists):
        raise IsolationError("reviewers have identical reading lists; reading lists must differ")
    return {
        "isolated": True,
        "draft_session": str(draft_session or ""),
        "reviewers": [r.to_dict() for r in translated],
        "recorded_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
    }


# ------------------------------------------------------------------ staged review (Phase 6)

import hashlib
import json
import re
from pathlib import Path
from typing import Callable

PROJECT_ROOT = Path(__file__).resolve().parents[3]
PERSONA_DIR = PROJECT_ROOT / "skills" / "_shared" / "personas"

STAGES: tuple[str, ...] = ("zoom_out", "comprehension", "design_critique", "implementation_readiness")
STAGE_PERSONA: dict[str, str] = {
    "zoom_out": "zoom-out",
    "comprehension": "comprehension",
    "design_critique": "design-critic",
    "implementation_readiness": "implementation-readiness",
}
SYNTHESIZER_PERSONA = "synthesizer"
SEVERITY_ORDER = {"blocker": 0, "major": 1, "minor": 2}

REFUSAL_MESSAGE = (
    "Review refused: no fresh-context subagent review is available. "
    "A review in the same context is not a Goldfish review — refusing rather than falling back."
)


class ReviewRefused(RuntimeError):
    """A Goldfish review cannot run without fresh, isolated reviewers."""


class BudgetExceeded(RuntimeError):
    """The review spend cap would be exceeded; the run stops and reports."""

    def __init__(self, spent_usd: float, limit_usd: float, *, report_path: str = "", stage: str = ""):
        self.spent_usd = round(float(spent_usd), 6)
        self.limit_usd = round(float(limit_usd), 6)
        self.report_path = report_path
        self.stage = stage
        super().__init__(
            f"review budget exceeded at stage {stage or 'intake'}: "
            f"spent ${self.spent_usd:.4f} > limit ${self.limit_usd:.4f}"
        )


@dataclass
class ReviewBudget:
    max_cost_usd: float | None = None
    reviewer_cost_usd: float = 0.02

    @classmethod
    def coerce(cls, value: Any) -> "ReviewBudget":
        if isinstance(value, ReviewBudget):
            return value
        if isinstance(value, dict):
            return cls(
                max_cost_usd=(float(value["max_cost_usd"]) if value.get("max_cost_usd") is not None else None),
                reviewer_cost_usd=float(value.get("reviewer_cost_usd") or 0.02),
            )
        return cls()


def persona_path(slug: str) -> Path:
    return PERSONA_DIR / f"{slug}.md"


def load_persona(slug: str) -> str:
    path = persona_path(slug)
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def persona_slugs() -> list[str]:
    return sorted(p.stem for p in PERSONA_DIR.glob("*.md")) if PERSONA_DIR.is_dir() else []


def _heading_set(text: str) -> set[str]:
    return {m.strip().lower() for m in re.findall(r"(?m)^#{1,3}\s+(.+?)\s*$", text)}


def heuristic_reviewer(
    artifact_text: str,
    *,
    persona: str,
    stage: str,
    artifact_path: str = "",
    project_root: Path | None = None,
) -> list[dict[str, Any]]:
    """Deterministic baseline reviewer (real model reviewers replace this via ``reviewer_fn``)."""
    text = artifact_text or ""
    findings: list[dict[str, Any]] = []
    headings = _heading_set(text)
    lines = text.splitlines()

    def add(severity: str, location: str, message: str) -> None:
        if len(findings) < 8:
            findings.append({"severity": severity, "persona": persona, "stage": stage,
                             "location": location, "message": message})

    if persona == "comprehension":
        if not (headings & {"overview", "summary", "goals"}):
            add("minor", "top", "document has no overview/goals section a fresh reader can anchor on")
        for index, line in enumerate(lines, start=1):
            if re.search(r"\b(TBD|TODO|\?\?\?)\b", line):
                add("major", f"line {index}", "undefined placeholder (TBD/TODO/???) leaves the reader guessing")
        for index, line in enumerate(lines, start=1):
            if len(line) > 260:
                add("minor", f"line {index}", "very long sentence; split it so the reader can follow the logic")
    elif persona == "design-critic":
        if "risk" not in text.lower():
            add("major", "whole document", "no risks/failure-modes section; unmitigated risk is undeclared")
        if re.search(r"\bshould work\b|\bobviously\b", text, re.I):
            add("major", "whole document", "assertion without evidence ('should work'/'obviously')")
    elif persona == "structural":
        required = ("overview", "acceptance", "risks")
        for section in required:
            if section not in headings and section not in text.lower():
                add("minor", "structure", f"missing expected section: {section}")
    elif persona == "implementation-readiness":
        if "acceptance criteria" not in text.lower() and "acceptance" not in headings:
            add("major", "whole document", "no acceptance criteria; implementer must invent done-ness")
        if re.search(r"\bopen question", text, re.I):
            add("minor", "whole document", "open questions remain; resolve before implementation")
        root = Path(project_root) if project_root else PROJECT_ROOT
        for line_index, line in enumerate(lines, start=1):
            for match in re.finditer(r"`([A-Za-z0-9_./-]+\.(?:py|ts|tsx|js|md|toml|yaml|json))`", line):
                rel = match.group(1)
                if "://" in line:
                    continue
                if not (root / rel).exists():
                    add("major", f"line {line_index}", f"referenced file does not exist: {rel}")
    elif persona == "zoom-out":
        if len(lines) > 120 and "non-goal" not in text.lower() and "alternatives" not in text.lower():
            add("minor", "whole document", "long design without non-goals or alternatives considered (YAGNI risk)")
    elif persona == "style":
        for index, line in enumerate(lines, start=1):
            if re.search(r"!|\bvery\b|\bamazing\b|\bworld-class\b", line, re.I):
                add("minor", f"line {index}", "subjective or exclamatory wording; replace with factual statements")
    elif persona == "codebase-details":
        root = Path(project_root) if project_root else PROJECT_ROOT
        for index, line in enumerate(lines, start=1):
            for match in re.finditer(r"`([A-Za-z0-9_./-]+\.(?:py|ts|tsx|js|md|toml|yaml|json))`", line):
                rel = match.group(1)
                if "://" in line:
                    continue
                if not (root / rel).exists():
                    add("major", f"line {index}", f"referenced file does not exist: {rel}")
    elif persona == "inventive-catalyst":
        if re.search(r"\btrade-?off\b", text, re.I):
            add("minor", "whole document", "trade-off stated; resolve the contradiction instead of accepting the trade")
    return findings


def _finding_line(finding: dict[str, Any]) -> str:
    return (f"- **{finding.get('severity', 'minor')}** · {finding.get('persona', '?')} · "
            f"{finding.get('location', '?')}: {finding.get('message', '')}")


def _write_stage_report(path: Path, *, stage: str, persona: str, reviewer: ReviewerContext,
                        artifact_sha: str, findings: list[dict[str, Any]], artifact_name: str) -> None:
    lines = [
        f"# Goldfish report — {stage} — reviewer {reviewer.reviewer_id}",
        "",
        f"- artifact: `{artifact_name}` (sha256 `{artifact_sha[:16]}`)",
        f"- persona: `{persona}` (`skills/_shared/personas/{persona}.md`)",
        f"- reviewer: `{reviewer.reviewer_id}` · session `{reviewer.session_id}`",
        f"- reading list: {', '.join(reviewer.reading_list) or '(artifact only)'}",
        "",
        "## Findings",
        "",
    ]
    if findings:
        lines.extend(_finding_line(f) for f in findings)
    else:
        lines.append("no findings")
    lines += ["", "## Checked", "",
              f"- artifact `{artifact_name}`",
              *[f"- reading list file `{item}`" for item in reviewer.reading_list],
              ""]
    path.write_text("\n".join(lines), encoding="utf-8")


def _synthesize(out_dir: Path, stem: str, findings: list[dict[str, Any]], *, artifact_sha: str,
                reviewer_count: int, stages: tuple[str, ...]) -> Path:
    ranked = sorted(findings, key=lambda f: (SEVERITY_ORDER.get(str(f.get("severity")), 9),
                                             str(f.get("persona")), str(f.get("location"))))
    seen: set[tuple[str, str]] = set()
    unique: list[dict[str, Any]] = []
    for finding in ranked:
        key = (str(finding.get("location")), str(finding.get("message")))
        if key in seen:
            continue
        seen.add(key)
        unique.append(finding)
    path = out_dir / f"{stem}_REVIEW.md"
    lines = [
        f"# Goldfish review — {stem}",
        "",
        f"- artifact sha256: `{artifact_sha}`",
        f"- reviewers: {reviewer_count} isolated fresh-context reviewers",
        f"- stages: {', '.join(stages)}",
        f"- findings: {len(unique)} (deduplicated from {len(findings)})",
        "",
        "## Consolidated findings",
        "",
    ]
    if unique:
        lines.extend(_finding_line(f) for f in unique)
    else:
        lines.append("no findings")
    lines.append("")
    path.write_text("\n".join(lines), encoding="utf-8")
    return path


def run_goldfish_review(
    artifact_path: str | Path,
    *,
    draft_session: str,
    reviewers: list[Any],
    out_dir: str | Path | None = None,
    budget: Any = None,
    subagent_available: bool = True,
    reviewer_fn: Callable[..., list[dict[str, Any]]] | None = None,
    work_item_id: str = "",
    project_root: str | Path | None = None,
) -> dict[str, Any]:
    """Run the staged Goldfish review. Refuses without fresh reviewers; enforces the spend cap."""
    if not subagent_available:
        raise ReviewRefused(REFUSAL_MESSAGE)
    isolation = ensure_isolated_reviewers(draft_session, reviewers)
    contexts = [ReviewerContext(
        reviewer_id=str(r.get("reviewer_id") if isinstance(r, dict) else r.reviewer_id),
        session_id=str(r.get("session_id") if isinstance(r, dict) else r.session_id),
        reading_list=tuple((r.get("reading_list") if isinstance(r, dict) else r.reading_list) or ()),
    ) for r in reviewers]

    artifact = Path(artifact_path)
    text = artifact.read_text(encoding="utf-8")
    artifact_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    out = Path(out_dir) if out_dir else artifact.parent
    out.mkdir(parents=True, exist_ok=True)
    review_budget = ReviewBudget.coerce(budget)
    total_units = len(contexts) * len(STAGES)
    estimated_total = round(total_units * review_budget.reviewer_cost_usd, 6)
    if review_budget.max_cost_usd is not None and estimated_total > review_budget.max_cost_usd + 1e-9:
        stop_path = out / "STOPPED_budget_exceeded.md"
        stop_path.write_text(
            f"# Goldfish review stopped: budget cap exceeded\n\n- estimated cost: ${estimated_total:.4f}\n"
            f"- cap: ${review_budget.max_cost_usd:.4f}\n- reviewers: {len(contexts)} · stages: {len(STAGES)}\n"
            f"- artifact: `{artifact.name}`\n", encoding="utf-8")
        raise BudgetExceeded(estimated_total, float(review_budget.max_cost_usd or 0.0),
                             report_path=str(stop_path), stage="intake")

    reports: list[str] = []
    all_findings: list[dict[str, Any]] = []
    spent = 0.0
    for stage in STAGES:
        persona = STAGE_PERSONA[stage]
        for reviewer in contexts:
            spent = round(spent + review_budget.reviewer_cost_usd, 6)
            if review_budget.max_cost_usd is not None and spent > review_budget.max_cost_usd + 1e-9:
                stop_path = out / "STOPPED_budget_exceeded.md"
                stop_path.write_text(
                    f"# Goldfish review stopped: budget cap exceeded\n\n- stage: {stage}\n"
                    f"- reviewer: {reviewer.reviewer_id}\n- spent: ${spent:.4f}\n"
                    f"- cap: ${review_budget.max_cost_usd:.4f}\n- reports written so far: {len(reports)}\n",
                    encoding="utf-8")
                raise BudgetExceeded(spent, float(review_budget.max_cost_usd), report_path=str(stop_path), stage=stage)
            if reviewer_fn is not None:
                findings = list(reviewer_fn(text, persona=persona, stage=stage, reviewer=reviewer) or [])
            else:
                findings = heuristic_reviewer(text, persona=persona, stage=stage,
                                              artifact_path=str(artifact), project_root=project_root)
            report_path = out / f"{artifact.stem}_{stage}_{reviewer.reviewer_id}.md"
            _write_stage_report(report_path, stage=stage, persona=persona, reviewer=reviewer,
                                artifact_sha=artifact_sha, findings=findings, artifact_name=artifact.name)
            reports.append(str(report_path))
            all_findings.extend(findings)

    consolidated = _synthesize(out, artifact.stem, all_findings, artifact_sha=artifact_sha,
                               reviewer_count=len(contexts), stages=STAGES)

    receipt_id = ""
    try:
        from distr.core.trust.receipts import append_receipt

        receipt = append_receipt("goldfish_review", {
            "artifact": str(artifact.name),
            "artifact_sha256": artifact_sha,
            "reviewer_count": len(contexts),
            "isolated": True,
            "draft_session": str(draft_session),
            "reviewers": [r.to_dict() for r in contexts],
            "isolation_record": isolation,
            "stages": list(STAGES),
            "report_path": str(consolidated),
            "stage_reports": reports,
            "findings_count": len(all_findings),
            "budget": {"spent_usd": spent, "limit_usd": review_budget.max_cost_usd, "exhausted": False},
        }, work_item_id=work_item_id)
        receipt_id = str((receipt or {}).get("receipt_id") or (receipt or {}).get("id") or "")
    except Exception:
        receipt_id = ""

    return {
        "refused": False,
        "isolated": True,
        "reviewer_count": len(contexts),
        "stages": list(STAGES),
        "reviewers": [r.to_dict() for r in contexts],
        "isolation": isolation,
        "stage_reports": reports,
        "consolidated_path": str(consolidated),
        "artifact_sha256": artifact_sha,
        "findings": sorted(all_findings, key=lambda f: SEVERITY_ORDER.get(str(f.get("severity")), 9)),
        "findings_count": len(all_findings),
        "receipt_id": receipt_id,
        "budget": {"spent_usd": spent, "limit_usd": review_budget.max_cost_usd, "exhausted": False},
    }
