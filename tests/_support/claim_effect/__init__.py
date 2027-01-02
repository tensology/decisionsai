"""Everyday claim-versus-effect harness.

Recording fakes, a scripted tool-loop driver, and a single invariant checker
for chat, Telegram, and voice requests. Development-cycle surfaces are out of
scope.
"""

from tests._support.claim_effect.capabilities import CAPABILITIES, Capability
from tests._support.claim_effect.coverage import COVERAGE, CoverageRegistry
from tests._support.claim_effect.driver import EverydayClaimEffectEnv, TurnOutcome, hypothesis_examples
from tests._support.claim_effect.invariants import InvariantViolation, check_invariants
from tests._support.claim_effect.world import Effect, FakeWorld

__all__ = [
    "CAPABILITIES",
    "COVERAGE",
    "Capability",
    "CoverageRegistry",
    "Effect",
    "EverydayClaimEffectEnv",
    "FakeWorld",
    "InvariantViolation",
    "TurnOutcome",
    "check_invariants",
    "hypothesis_examples",
]
