"""Battlefield evaluation & regression framework for DecisionsAI.

Exercises real orchestrator routing, tool exposure, guardrails, TTS/Telegram
readability, initiative policy, and optional sandboxed live-LLM execution.
"""

from distr.core.evals.harvester import HarvestedFailure, harvest_conversation_mistakes
from distr.core.evals.readability import ReadabilityReport, grade_response
from distr.core.evals.runner import (
    CaseResult,
    SuiteReport,
    format_scorecard,
    run_deterministic_suite,
    run_live_llm_suite,
)
from distr.core.evals.triage import LaneDecision, classify_orchestrator_lane

__all__ = [
    "CaseResult",
    "HarvestedFailure",
    "LaneDecision",
    "ReadabilityReport",
    "SuiteReport",
    "classify_orchestrator_lane",
    "format_scorecard",
    "grade_response",
    "harvest_conversation_mistakes",
    "run_deterministic_suite",
    "run_live_llm_suite",
]
