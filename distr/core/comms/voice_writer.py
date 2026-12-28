"""Chief-of-staff digest grouping and optional LLM rewriter with strict fallback."""

from __future__ import annotations

import re
from typing import Callable

from distr.core.comms.voice_guard import find_robotic_leaks, sanitize_owner_text

_PROJECT_PAREN_JOB_RE = re.compile(r"^(?P<project>.+?)\s*\((?P<job>[^)]+)\)\s*$")
_LOAD_LATEST_DB_RE = re.compile(
    r"^Load\s+latest\s+(?P<project>.+?)\s+(?:DB|database)\s*$",
    re.I,
)
_DB_JOB_FAMILY_RE = re.compile(
    r"\b(?:load\s+latest\s+(?:db|database)|(?:db|database)\s*(?:load|sync)|sync\s+(?:latest\s+)?(?:db|database))\b",
    re.I,
)
_ROUTINE_CLEAN_OUTCOMES = frozenset(
    {
        "finished cleanly",
        "completed cleanly",
        "succeeded",
        "done",
        "ok",
        "passed",
        "all checks passed",
        "up to date",
        "synced",
    }
)
_ATTENTION_WORDS_RE = re.compile(
    r"\b(?:fail|failed|error|warn|warning|blocked|waiting|almost full|needs? your|please|missing|timeout|stopped)\b",
    re.I,
)


def _parse_completed_item(item: dict) -> tuple[str, str, str, str, str]:
    """Return (project, job_key, plural_label, norm_outcome, display_text) for a completed item."""
    raw_text = sanitize_owner_text(str(item.get("text") or ""), max_chars=260)
    if not raw_text:
        return ("", "", "", "", "")

    project = sanitize_owner_text(str(item.get("project") or ""), max_chars=80).rstrip(".!?: ")
    title = sanitize_owner_text(str(item.get("title") or ""), max_chars=120).rstrip(".!?: ")
    job = ""
    outcome = ""

    if ":" in raw_text:
        prefix, body = raw_text.split(":", 1)
        prefix = prefix.strip()
        outcome = body.strip()
        m_paren = _PROJECT_PAREN_JOB_RE.match(prefix)
        m_load = _LOAD_LATEST_DB_RE.match(prefix)
        if m_paren:
            project = project or m_paren.group("project").strip()
            job = m_paren.group("job").strip()
        elif m_load:
            project = project or m_load.group("project").strip()
            job = "Load latest DB"
        elif project and title:
            job = re.sub(re.escape(project), "", title, flags=re.I).strip(" -()")
    else:
        m_load = _LOAD_LATEST_DB_RE.match(raw_text.rstrip("."))
        if m_load:
            project = project or m_load.group("project").strip()
            job = "Load latest DB"
            outcome = "Finished cleanly."
        elif project and title:
            job = re.sub(re.escape(project), "", title, flags=re.I).strip(" -()")
            outcome = raw_text

    if not project or not job or not outcome:
        return ("", "", "", "", raw_text)

    norm_outcome = re.sub(r"[.!?]+$", "", outcome).strip().lower()
    if not norm_outcome or len(norm_outcome) > 64 or _ATTENTION_WORDS_RE.search(norm_outcome):
        return ("", "", "", "", raw_text)

    if _DB_JOB_FAMILY_RE.search(job) or _LOAD_LATEST_DB_RE.match(title):
        job_key = "database_load"
        plural_label = "database loads"
    else:
        clean_job = re.sub(r"\s+", " ", job).strip().lower()
        if not clean_job:
            return ("", "", "", "", raw_text)
        job_key = clean_job
        plural_label = clean_job if clean_job.endswith("s") else f"{clean_job}s"

    return (project, job_key, plural_label, norm_outcome, raw_text)


def _format_grouped_line(projects: list[str], plural_label: str, norm_outcome: str) -> str:
    unique_projects: list[str] = []
    seen: set[str] = set()
    for proj in projects:
        key = proj.casefold()
        if key not in seen:
            seen.add(key)
            unique_projects.append(proj)

    count = len(unique_projects)
    prefix = "Both" if count == 2 else f"All {count}"
    if norm_outcome in _ROUTINE_CLEAN_OUTCOMES:
        outcome_phrase = "finished cleanly" if norm_outcome in {"finished cleanly", "completed cleanly", "succeeded", "done", "ok"} else norm_outcome
    else:
        outcome_phrase = f"finished cleanly ({norm_outcome})"
    line = f"{prefix} {plural_label} {outcome_phrase} ({', '.join(unique_projects)})."
    return sanitize_owner_text(line, max_chars=320)


def group_completed_digest_items(items: list[dict]) -> list[str]:
    """Collapse sibling completed jobs with the same routine outcome into one clean line.

    Distinct outcomes and non-sibling items are preserved as crisp individual lines
    in their original order.
    """
    if not items:
        return []

    parsed: list[tuple[str, str, str, str, str]] = []
    groups: dict[tuple[str, str], dict] = {}

    for item in items:
        if not isinstance(item, dict):
            continue
        project, job_key, plural_label, norm_outcome, display_text = _parse_completed_item(item)
        if not display_text:
            continue
        parsed.append((project, job_key, plural_label, norm_outcome, display_text))
        if project and job_key and norm_outcome:
            key = (job_key, norm_outcome)
            entry = groups.setdefault(
                key,
                {"plural_label": plural_label, "projects": [], "items": []},
            )
            entry["projects"].append(project)
            entry["items"].append(display_text)

    emitted_groups: set[tuple[str, str]] = set()
    lines: list[str] = []

    for project, job_key, _plural_label, norm_outcome, display_text in parsed:
        key = (job_key, norm_outcome)
        group = groups.get(key) if project and job_key and norm_outcome else None
        if group is not None and len(group["items"]) >= 2:
            if key in emitted_groups:
                continue
            emitted_groups.add(key)
            lines.append(_format_grouped_line(group["projects"], group["plural_label"], norm_outcome))
        else:
            lines.append(display_text)

    return lines


def _sanitize_multiline_digest(text: str) -> str:
    """Sanitize a multi-line digest while preserving paragraph and bullet structure."""
    raw_lines = str(text or "").splitlines()
    out_lines: list[str] = []
    for raw_line in raw_lines:
        stripped = raw_line.strip()
        if not stripped:
            if out_lines and out_lines[-1] != "":
                out_lines.append("")
            continue
        if stripped.startswith("- "):
            clean_body = sanitize_owner_text(stripped[2:], max_chars=420)
            if clean_body:
                out_lines.append(f"- {clean_body}")
        else:
            clean_line = sanitize_owner_text(stripped, max_chars=420)
            if clean_line:
                out_lines.append(clean_line)
    while out_lines and out_lines[-1] == "":
        out_lines.pop()
    return "\n".join(out_lines).strip()


def polish_digest_message(
    items: list[dict],
    *,
    deterministic_fallback: str,
    llm_rewriter: Callable[[list[dict], str], str] | None = None,
) -> str:
    """Optionally polish a digest via *llm_rewriter* with strict leak-free fallback."""
    fallback = str(deterministic_fallback or "").strip()
    if llm_rewriter is None:
        return fallback

    try:
        candidate = llm_rewriter(items, fallback)
    except Exception:
        return fallback

    if not isinstance(candidate, str) or not candidate.strip():
        return fallback

    # Reject any rewrite that leaks internal/robotic tokens or Unicode em/en dashes.
    if "\u2014" in candidate or "\u2013" in candidate or find_robotic_leaks(candidate):
        return fallback

    cleaned = _sanitize_multiline_digest(candidate)
    if not cleaned:
        return fallback
    if "\u2014" in cleaned or "\u2013" in cleaned or find_robotic_leaks(cleaned):
        return fallback
    return cleaned
