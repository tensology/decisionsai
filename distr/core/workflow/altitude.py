"""Altitude and depth normalisation for Development work contracts.

A request can arrive at the wrong altitude (a vague aspiration, an
over-prescriptive implementation detail) and without an explicit depth plan.
This module lifts/pushes the request to an inspectable contract before the
WorkItem compiler builds chunks. It is deliberately deterministic and
side-effect free; planner/model refinement can enrich the same fields later.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

_CHECKBOX_RE = re.compile(r"^\s*(?:[-*]\s*)?\[[ xX]\]\s*(.+)$")
_BULLET_RE = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+(.+)$")
_PATH_TOKEN_RE = re.compile(
    r"(?<![\w/])(?:[\w.-]+/)*[\w.-]+\.(?:py|js|jsx|ts|tsx|css|html|json|md|toml|ya?ml|sh|sql|vue|svelte)(?![\w])"
)
_COMMAND_RE = re.compile(
    r"^\s*(?:pytest|python(?:\s+-m)?\s+pytest|npm|pnpm|yarn|node|go\s+test|cargo\s+test|make\s+test|bash|sh)\b"
)
_TEST_HINT_RE = re.compile(r"(?i)\b(?:tests?|pytest|regression|playwright|npm test|assert)\b")
_VAGUE_OBJECTS = {
    "it", "this", "that", "them", "these", "those", "me", "us", "something", "anything",
    "stuff", "things", "better", "more", "again", "around",
}
_NON_GOAL_LINE_RE = re.compile(
    r"(?i)^(?:\s*(?:[-*]\s*)?(?:non[- ]?goals?|out\s+of\s+scope|not\s+in\s+scope)\s*[:\-]\s*"
    r"|(?:don'?t|do\s+not|never)\s+"
    r"|leave\s+(.{1,80}?)\s+(?:alone|untouched|as[- ]is)\b)"
)
_CONSTRAINT_RE = re.compile(
    r"(?i)\b(?:must|only|never|without|keep|preserve|do\s+not\s+break|no\s+changes\s+to|"
    r"don'?t\s+break|constraint|requirement)\b"
)
_UNCERTAIN_RE = re.compile(r"(?i)\b(?:tbd|todo|unclear|not\s+sure|decide|which\s+one|open\s+question)\b")
_OUTCOME_RE = re.compile(
    r"(?i)\b(?:increase|improve|reduce|grow|boost|delight|onboarding|conversion|retention|"
    r"revenue|experience|usability|performance|reliability|outcome)\b"
)


def _clean(value: Any, limit: int = 500) -> str:
    return " ".join(str(value or "").split())[:limit]


def _list(value: Any, limit: int = 40) -> list[str]:
    if value in (None, ""):
        return []
    raw = value if isinstance(value, (list, tuple, set)) else [value]
    out: list[str] = []
    for item in raw:
        text = _clean(item, 500)
        if text and text not in out:
            out.append(text)
        if len(out) >= limit:
            break
    return out


def _lines(text: str) -> list[str]:
    return [line.strip() for line in str(text or "").splitlines() if line.strip()]


def _extract_non_goals(lines: list[str]) -> list[str]:
    out: list[str] = []
    for line in lines:
        if _CHECKBOX_RE.match(line):
            continue
        clean = _BULLET_RE.sub(r"\1", line).strip()
        if not _NON_GOAL_LINE_RE.match(clean):
            continue
        match = re.match(
            r"(?i)^(?:non[- ]?goals?|out\s+of\s+scope|not\s+in\s+scope)\s*[:\-]\s*(.+)$",
            clean,
        )
        if match:
            out.append(_clean(match.group(1)))
            continue
        match = re.match(r"(?i)^(?:don'?t|do\s+not|never)\s+(.+)$", clean)
        if match:
            out.append(_clean(match.group(1)).rstrip("."))
            continue
        match = re.match(r"(?i)^leave\s+(.{1,80}?)\s+(?:alone|untouched|as[- ]is)\b(.+)?$", clean)
        if match:
            rest = f"{match.group(1)} {match.group(2) or ''}".strip()
            out.append(_clean(f"leave {rest}" if not rest.lower().startswith("leave") else rest))
    return _list(out)


def _extract_constraints(lines: list[str]) -> list[str]:
    out: list[str] = []
    for line in lines:
        if _CHECKBOX_RE.match(line):
            continue
        clean = _BULLET_RE.sub(r"\1", line).strip()
        if _NON_GOAL_LINE_RE.match(clean):
            continue
        if _CONSTRAINT_RE.search(clean):
            out.append(_clean(clean))
    return _list(out)


def _extract_commands(lines: list[str]) -> list[str]:
    out: list[str] = []
    for line in lines:
        clean = _BULLET_RE.sub(r"\1", line).strip().strip("`")
        if _COMMAND_RE.match(clean):
            out.append(_clean(clean))
            continue
        for match in re.finditer(r"`([^`]+)`", line):
            candidate = match.group(1).strip()
            if _COMMAND_RE.match(candidate):
                out.append(_clean(candidate))
    return _list(out)


def _extract_surfaces(text: str) -> list[str]:
    found: list[str] = []
    for match in _PATH_TOKEN_RE.finditer(str(text or "")):
        token = match.group(0).strip().strip(".,;:()[]{}\"'")
        if token and token not in found:
            found.append(token)
    return found[:40]


def _task_titles(tasks: Iterable[Any] | None, lines: list[str], goal: str) -> list[str]:
    if tasks is not None:
        raw = tasks if isinstance(tasks, (list, tuple)) else [tasks]
        titles = []
        for task in raw:
            if isinstance(task, dict):
                title = _clean(task.get("title") or task.get("name") or task.get("summary") or task.get("instruction"), 300)
            else:
                title = _clean(task, 300)
            if title:
                titles.append(title)
        if titles:
            return titles
    bullets = []
    for line in lines:
        if _CHECKBOX_RE.match(line):
            continue
        match = _BULLET_RE.match(line)
        if match:
            title = _clean(match.group(1), 300)
            if title:
                bullets.append(title)
    return bullets if len(bullets) > 1 else []


def _open_questions(text: str, *, task_count: int, actionable: bool) -> list[str]:
    questions: list[str] = []
    for line in _lines(text):
        clean = _BULLET_RE.sub(r"\1", line).strip()
        if _UNCERTAIN_RE.search(clean):
            questions.append(_clean(clean, 300))
    if actionable and not task_count:
        words = re.findall(r"[a-z0-9']+", text.lower())
        stripped = [word for word in words if word not in {"please", "can", "you", "could", "would", "will", "the", "a", "an", "to", "and", "then", "also", "now", "fix", "update", "change", "add", "make", "build", "create"}]
        if words and len(words) <= 4 and (not stripped or all(word in _VAGUE_OBJECTS for word in stripped)):
            questions.append("What specifically should I change, and what result should I verify?")
    return _list(questions, limit=12)


def depth_checklist(depth: str) -> list[str]:
    key = str(depth or "bounded").strip().lower()
    if key == "surface":
        return [
            "Make the targeted change only in the allowed surface.",
            "Run the targeted check or test for the change.",
        ]
    if key == "deep":
        return [
            "Trace the root cause and affected callers/dependents before editing.",
            "Implement the change inside allowed paths and preserve invariants.",
            "Run integration and edge-case checks and record structured evidence.",
            "Pass independent adversarial review before merge.",
        ]
    return [
        "Read the affected files, callers and existing tests before editing.",
        "Implement the change inside the allowed paths and respect non-goals.",
        "Run the checks and self-review against acceptance and invariants.",
    ]


def infer_altitude(
    text: str,
    *,
    task_count: int = 0,
    surfaces: list[str] | None = None,
    complexity: str = "",
    risk: str = "",
    acceptance_count: int = 0,
) -> str:
    """Classify the request's altitude band."""
    surfaces = surfaces or []
    risk_key = str(risk or "").lower()
    complexity_key = str(complexity or "").lower()
    words = re.findall(r"[a-z0-9']+", str(text or "").lower())
    if (
        task_count > 1
        or len(surfaces) > 2
        or (len(surfaces) >= 2 and acceptance_count >= 2)
        or risk_key in {"high", "critical"}
        or complexity_key in {"heavy", "critical"}
    ):
        return "plan"
    if _OUTCOME_RE.search(str(text or "")) and not surfaces and acceptance_count == 0:
        return "outcome"
    if surfaces or (task_count == 1 and words and len(words) <= 40):
        return "execution"
    if len(words) <= 12:
        return "outcome"
    return "plan"


def infer_depth(
    text: str,
    *,
    task_count: int = 0,
    surfaces: list[str] | None = None,
    complexity: str = "",
    risk: str = "",
    open_questions: list[str] | None = None,
) -> str:
    """Choose reconnaissance/verification depth from risk and uncertainty."""
    surfaces = surfaces or []
    open_questions = open_questions or []
    risk_key = str(risk or "").lower()
    complexity_key = str(complexity or "").lower()
    words = re.findall(r"[a-z0-9']+", str(text or "").lower())
    if (
        risk_key in {"high", "critical"}
        or complexity_key in {"heavy", "critical"}
        or len(surfaces) >= 3
        or open_questions
        or len(words) > 140
        or (_OUTCOME_RE.search(str(text or "")) and not surfaces and len(words) > 4)
    ):
        return "deep"
    if (
        complexity_key in {"standard", "medium"}
        or task_count > 1
        or len(surfaces) == 2
        or risk_key == "medium"
        or _TEST_HINT_RE.search(str(text or "")) and _OUTCOME_RE.search(str(text or ""))
    ):
        return "bounded"
    if task_count <= 1 and len(surfaces) <= 1 and len(words) <= 35 and risk_key in {"", "low"} and complexity_key in {"", "light", "low"}:
        return "surface"
    return "bounded"


def normalize_request(
    text: str,
    *,
    tasks: Iterable[Any] | None = None,
    acceptance: Iterable[Any] | None = None,
    non_goals: Iterable[Any] | None = None,
    constraints: Iterable[Any] | None = None,
    invariants: Iterable[Any] | None = None,
    affected_surfaces: Iterable[Any] | None = None,
    test_commands: Iterable[Any] | None = None,
    open_questions: Iterable[Any] | None = None,
    assumptions: Iterable[Any] | None = None,
    complexity: str = "",
    risk: str = "",
    actionable: bool = True,
) -> dict[str, Any]:
    """Extract contract fields for a request at the right altitude/depth."""
    raw = str(text or "").strip()
    lines = _lines(raw)
    task_titles = _task_titles(tasks, lines, raw)
    task_count = len(task_titles) if task_titles else (1 if actionable else 0)
    commands = _list(test_commands) or _extract_commands(lines)
    surface_source = raw
    for command in commands:
        surface_source = surface_source.replace(command, " ")
    surfaces = _list(affected_surfaces) or _extract_surfaces(surface_source)
    extracted_acceptance = []
    for line in lines:
        match = _CHECKBOX_RE.match(line)
        if match:
            extracted_acceptance.append(_clean(match.group(1)))
    acceptance_items = _list(acceptance) or extracted_acceptance
    non_goal_items = _list(non_goals) or _extract_non_goals(lines)
    constraint_items = _list(constraints) or _extract_constraints(lines)
    question_items = _list(open_questions) or _open_questions(raw, task_count=task_count, actionable=actionable)
    complexity_key = _clean(complexity or "", 20).lower()
    risk_key = _clean(risk or "", 20).lower()
    altitude = infer_altitude(
        raw, task_count=task_count, surfaces=surfaces, complexity=complexity_key, risk=risk_key,
        acceptance_count=len(acceptance_items),
    )
    depth = infer_depth(
        raw, task_count=task_count, surfaces=surfaces, complexity=complexity_key,
        risk=risk_key, open_questions=question_items,
    )
    response_policy = "clarify" if question_items else ("ack_then_final" if actionable else "answer_now")
    return {
        "altitude": altitude,
        "depth": depth,
        "acceptance": acceptance_items,
        "non_goals": non_goal_items,
        "constraints": constraint_items,
        "invariants": _list(invariants),
        "affected_surfaces": surfaces,
        "test_commands": commands,
        "open_questions": question_items,
        "assumptions": _list(assumptions),
        "response_policy": response_policy,
        "readiness": {"evaluated": False, "score": None, "action": "pending", "checks": {}, "blocking": []},
    }


def normalize_work_item(work_item: dict[str, Any]) -> dict[str, Any]:
    """Return a schema-2 WorkItem view compatible with existing schema-1 data."""
    if not isinstance(work_item, dict):
        return {}
    item = dict(work_item)
    goal = str(item.get("goal") or "")
    task_titles = [
        str(chunk.get("title") or chunk.get("goal") or "")
        for chunk in (item.get("chunks") or [])
        if isinstance(chunk, dict) and (chunk.get("title") or chunk.get("goal"))
    ]
    fields = normalize_request(
        goal,
        tasks=task_titles if len(task_titles) > 1 else None,
        acceptance=item.get("acceptance"),
        non_goals=item.get("non_goals"),
        constraints=item.get("constraints"),
        invariants=item.get("invariants"),
        affected_surfaces=item.get("affected_surfaces"),
        test_commands=item.get("test_commands"),
        open_questions=item.get("open_questions"),
        assumptions=item.get("assumptions"),
        complexity=str(item.get("complexity") or ""),
        risk=str(item.get("risk") or ""),
    )
    for key, value in fields.items():
        if key in {"acceptance"}:
            item.setdefault(key, value)
        elif item.get(key) in (None, "", [], {}):
            item[key] = value
    item["schema"] = max(2, int(item.get("schema") or 1))
    normalized_chunks = []
    for chunk in item.get("chunks") or []:
        if not isinstance(chunk, dict):
            continue
        next_chunk = dict(chunk)
        next_chunk.setdefault("depth", item.get("depth") or "bounded")
        next_chunk.setdefault("non_goals", list(item.get("non_goals") or []))
        next_chunk.setdefault("invariants", list(item.get("invariants") or []))
        if not next_chunk.get("depth_checklist"):
            next_chunk["depth_checklist"] = depth_checklist(next_chunk.get("depth") or item.get("depth") or "bounded")
        next_chunk.setdefault("context_packet_ref", None)
        normalized_chunks.append(next_chunk)
    item["chunks"] = normalized_chunks
    return item
