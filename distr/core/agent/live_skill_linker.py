"""Live Skill Linker — dynamic per-turn skill selection across all repo skills.

Replaces static 10-row prompt tables by indexing every ``skills/*/SKILL.md``
frontmatter (280+ skills) into a lightweight cached in-memory catalog and
linking at most 1-2 high-signal skills per conversational turn.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import threading
from typing import Iterable, Sequence

_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_-]{1,}")
_FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---", re.DOTALL)
_STOPWORDS: frozenset[str] = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "into", "when", "what",
    "how", "can", "you", "your", "our", "use", "using", "used", "about", "just",
    "want", "need", "help", "make", "have", "does", "not", "are", "was", "were",
    "will", "would", "could", "should", "all", "any", "one", "two", "more", "than",
    "also", "only", "very", "here", "there", "they", "them", "their", "then",
})


@dataclass(frozen=True)
class SkillRecord:
    """Indexed metadata for one SKILL.md entry."""

    name: str
    description: str
    path: str
    tokens: frozenset[str]


@dataclass(frozen=True)
class LinkedSkill:
    """One skill linked to the current user turn."""

    name: str
    description: str
    path: str
    score: float
    matched_terms: tuple[str, ...]


def _tokenize(text: str) -> set[str]:
    out: set[str] = set()
    for raw in _TOKEN_RE.findall((text or "").lower()):
        for part in [raw, *raw.replace("_", "-").split("-")]:
            if len(part) >= 2 and part not in _STOPWORDS:
                out.add(part)
    return out


def _parse_frontmatter(raw_text: str, fallback_name: str) -> tuple[str, str]:
    match = _FRONTMATTER_RE.match(raw_text)
    if not match:
        first_line = next((ln.strip("# ").strip() for ln in raw_text.splitlines() if ln.strip()), "")
        return fallback_name, first_line[:240]
    block = match.group(1)
    name = fallback_name
    desc_lines: list[str] = []
    in_desc = False
    for line in block.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if stripped.startswith("name:"):
            in_desc = False
            val = stripped.split(":", 1)[1].strip().strip("\"'")
            if val:
                name = val
        elif stripped.startswith("description:"):
            val = stripped.split(":", 1)[1].strip().strip("\"'")
            if val in {">", "|", ">-", "|-"}:
                in_desc = True
            elif val:
                desc_lines.append(val)
                in_desc = True
        elif in_desc and (line.startswith("  ") or line.startswith("\t")):
            desc_lines.append(stripped)
        else:
            in_desc = False
    description = " ".join(desc_lines).strip()
    return name, description[:320]


def _default_skills_dir() -> Path:
    return Path(__file__).resolve().parents[3] / "skills"


class LiveSkillLinker:
    """Fast, thread-safe in-memory index over ``skills/*/SKILL.md``."""

    def __init__(self, skills_dir: Path | str | None = None) -> None:
        self._skills_dir = Path(skills_dir) if skills_dir is not None else _default_skills_dir()
        self._lock = threading.RLock()
        self._records: list[SkillRecord] = []
        self._loaded = False

    @property
    def skill_count(self) -> int:
        self._ensure_loaded()
        return len(self._records)

    def reload(self) -> int:
        with self._lock:
            self._records = self._scan_skills()
            self._loaded = True
            return len(self._records)

    def _ensure_loaded(self) -> None:
        if self._loaded:
            return
        with self._lock:
            if not self._loaded:
                self._records = self._scan_skills()
                self._loaded = True

    def _scan_skills(self) -> list[SkillRecord]:
        if not self._skills_dir.is_dir():
            return []
        records: list[SkillRecord] = []
        for entry in sorted(self._skills_dir.iterdir()):
            if not entry.is_dir() or entry.name.startswith(".") or entry.name.startswith("_"):
                continue
            skill_md = entry / "SKILL.md"
            if not skill_md.is_file():
                continue
            try:
                head = skill_md.read_text(encoding="utf-8", errors="ignore")[:2400]
            except OSError:
                continue
            name, description = _parse_frontmatter(head, entry.name)
            tokens = frozenset(_tokenize(f"{name} {entry.name} {description}"))
            records.append(
                SkillRecord(
                    name=name,
                    description=description,
                    path=str(skill_md),
                    tokens=tokens,
                )
            )
        return records

    def link(
        self,
        user_message: str,
        *,
        max_skills: int = 2,
        min_score: float = 1.5,
    ) -> list[LinkedSkill]:
        """Return up to ``max_skills`` skills relevant to ``user_message``."""
        self._ensure_loaded()
        query = (user_message or "").strip()
        if not query or not self._records:
            return []
        query_lower = query.lower()
        q_tokens = _tokenize(query)
        if not q_tokens:
            return []

        scored: list[LinkedSkill] = []
        for rec in self._records:
            name_lower = rec.name.lower()
            name_phrase = name_lower.replace("-", " ").replace("_", " ")
            exact_name_hit = (
                name_lower in query_lower
                or (len(name_phrase) >= 4 and name_phrase in query_lower)
            )
            overlap = q_tokens & rec.tokens
            if not overlap and not exact_name_hit:
                continue
            name_tokens = _tokenize(rec.name)
            name_overlap = q_tokens & name_tokens
            score = (
                (4.0 if exact_name_hit else 0.0)
                + len(name_overlap) * 1.6
                + len(overlap) * 0.75
            )
            if score >= min_score:
                scored.append(
                    LinkedSkill(
                        name=rec.name,
                        description=rec.description,
                        path=rec.path,
                        score=round(score, 3),
                        matched_terms=tuple(sorted(overlap))[:6],
                    )
                )

        scored.sort(key=lambda item: (-item.score, item.name))
        return scored[: max(1, int(max_skills))]


_DEFAULT_LINKER: LiveSkillLinker | None = None
_DEFAULT_LOCK = threading.Lock()


def get_live_skill_linker() -> LiveSkillLinker:
    global _DEFAULT_LINKER
    if _DEFAULT_LINKER is None:
        with _DEFAULT_LOCK:
            if _DEFAULT_LINKER is None:
                _DEFAULT_LINKER = LiveSkillLinker()
    return _DEFAULT_LINKER


def link_skills_for_turn(
    user_message: str,
    *,
    max_skills: int = 2,
    min_score: float = 1.5,
) -> list[LinkedSkill]:
    """Convenience wrapper returning up to ``max_skills`` matched skills."""
    return get_live_skill_linker().link(user_message, max_skills=max_skills, min_score=min_score)


def format_linked_skills_block(linked: Sequence[LinkedSkill]) -> str:
    """Format matched skills as a compact prompt block for the current turn."""
    if not linked:
        return ""
    lines = ["## Matched Skills For This Turn"]
    for item in linked:
        summary = item.description[:180] if item.description else "Invoke this skill for the request."
        lines.append(f"- **{item.name}**: {summary}")
    return "\n".join(lines)
