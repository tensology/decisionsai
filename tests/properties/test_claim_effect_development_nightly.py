"""Longer nightly Development claim-versus-effect profile."""
from __future__ import annotations

import os

import pytest
from hypothesis import settings as hyp_settings
from hypothesis.stateful import RuleBasedStateMachine

from tests._support.claim_effect.dev_driver import DevelopmentLifecycleEnv, development_examples, development_steps
from tests.properties.test_claim_effect_development_machine import DevelopmentClaimEffectMachine

pytestmark = pytest.mark.slow


def _nightly_enabled() -> bool:
    return (os.environ.get("CLAIM_EFFECT_PROFILE") or "").strip().lower() in {"nightly", "slow"}


@pytest.mark.skipif(not _nightly_enabled(), reason="nightly claim-effect profile only")
def test_nightly_full_lifecycle_twice():
    for _ in range(2):
        with DevelopmentLifecycleEnv() as env:
            env.plan_and_ticket()
            env.start_workflow()
            env.thread_turn("success")
            env.spawn_child()
            env.delegate()
            env.run_swarm()
            env.run_lanes()
            env.review_and_gate()
            env.handover()
            env.complete()
            env.quit_and_restart()
            env.check()


if _nightly_enabled():
    class NightlyDevelopmentClaimEffectMachine(DevelopmentClaimEffectMachine):
        """Same machine with a larger nightly budget."""

    NightlyDevelopmentClaimEffectMachine.TestCase.settings = hyp_settings(
        max_examples=8,
        stateful_step_count=16,
        deadline=None,
    )
    TestNightlyDevelopmentClaimEffectMachine = NightlyDevelopmentClaimEffectMachine.TestCase
