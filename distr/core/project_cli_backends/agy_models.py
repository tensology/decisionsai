"""Antigravity CLI model ids that the Gemini REST API does not serve.

``agy models`` lists effort-suffixed ids such as ``gemini-4-neon-medium``.
Those ids are valid for the Antigravity CLI and invalid for
``generativelanguage.googleapis.com`` ``generateContent``.
"""
from __future__ import annotations

import re

_AGY_EFFORT_SUFFIX = re.compile(
    r"^(?:gemini-(?:4-)?(?:neon|carbon|helium|hydrogen)|claude-(?:opus|sonnet)-5-[56])-"
    r"(?:low|medium|high|xhigh)$",
    re.I,
)
_AGY_ORCHESTRATOR = re.compile(r"^gemini-pro-orchestrator(?:-neon)?$", re.I)


def is_agy_cli_only_model(model: str | None) -> bool:
    """True when ``model`` is an Antigravity CLI id, not a Gemini API model id."""
    value = str(model or "").strip()
    if not value:
        return False
    if "/" in value:
        value = value.rsplit("/", 1)[-1]
    return bool(_AGY_EFFORT_SUFFIX.fullmatch(value) or _AGY_ORCHESTRATOR.fullmatch(value))
