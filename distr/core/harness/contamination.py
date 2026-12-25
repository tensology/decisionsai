"""Tripwires: proposals, adopted harnesses and experience entries must not smuggle grader verdicts.

Adapted from Harness²'s contamination guards: evaluator verdict text (grader/rubric/score
markers, pass/fail verdicts, expected answer keys) must never enter model-visible harness context
or a skill-factory edit. An optional leak-glob check rejects benchmark/eval file paths.
"""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path
from typing import Sequence

VERDICT_MARKERS = (
    "grader verdict", "grader_verdict", "graderverdict", "rubric score", "rubric_score",
    "expected_symbols", "expect_symbols", "expected_answer", "answer_key", "score 1.0",
)
VERDICT_NAME_RE = re.compile(r"(verdict|rubric|answer[_-]?key|expected[_-]?symbols)", re.IGNORECASE)


def find_verdict_marker(text: str) -> str | None:
    low = str(text).lower()
    for marker in VERDICT_MARKERS:
        if marker in low:
            return marker
    return None


def assert_no_verdict_text(text: str, *, where: str = "proposal") -> None:
    marker = find_verdict_marker(text)
    if marker:
        raise ValueError(
            f"contamination: {where} contains verdict marker {marker!r}; grader verdicts must never "
            "enter model-visible harness context or authored skill edits")


def assert_tree_has_no_verdicts(tree: dict, *, where: str = "harness tree") -> None:
    for key, value in (tree or {}).items():
        text = value if isinstance(value, str) else __import__("json").dumps(value, default=str)
        assert_no_verdict_text(f"{key}\n{text}", where=f"{where}[{key}]")


def assert_no_leak_paths(root: str | Path, globs: Sequence[str]) -> None:
    base = Path(root)
    if not globs:
        return
    if not base.exists():
        return
    for p in base.rglob("*"):
        rel = str(p.relative_to(base))
        for pattern in globs:
            if fnmatch.fnmatch(rel, pattern):
                raise ValueError(f"contamination: leak path {rel!r} matches forbidden pattern {pattern!r}")


def assert_safe_filename(name: str) -> None:
    if VERDICT_NAME_RE.search(name):
        raise ValueError(f"contamination: filename {name!r} looks like a grader verdict artifact")


def assert_proposal_clean(proposal: dict) -> None:
    """Reject skill-factory proposals that carry evaluator verdict text in any authored field."""
    import json

    for field_name in ("skill_md", "description", "new_description", "summary"):
        value = proposal.get(field_name)
        if value:
            assert_no_verdict_text(str(value), where=f"proposal.{field_name}")
    for value in proposal.get("negative_triggers") or []:
        assert_no_verdict_text(str(value), where="proposal.negative_triggers")
    assert_no_verdict_text(json.dumps(proposal.get("eval_case") or {}, default=str),
                           where="proposal.eval_case")
