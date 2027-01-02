"""Longer nightly claim-versus-effect profile."""
from __future__ import annotations

import os

import pytest
from hypothesis import given, settings as hyp_settings
from hypothesis import strategies as st

from distr.core.evals.real_pipeline_harness import ScriptedStreamTurn
from tests._support.claim_effect.driver import EverydayClaimEffectEnv

pytestmark = pytest.mark.slow


def _nightly_enabled() -> bool:
    return (os.environ.get("CLAIM_EFFECT_PROFILE") or "").strip().lower() in {"nightly", "slow"}


@pytest.mark.skipif(not _nightly_enabled(), reason="nightly claim-effect profile only")
@hyp_settings(max_examples=25, deadline=None)
@given(payload=st.text(alphabet="abcdefghijk ", min_size=1, max_size=24))
def test_nightly_telegram_text_payloads_round_trip(payload):
    text = payload.strip() or "hello"
    turns = [
        ScriptedStreamTurn(tool_calls=[{"id": "n1", "name": "send_message_to_telegram", "arguments": {"message": text}}]),
        ScriptedStreamTurn(text_chunks=[f"Sent {text} to Telegram."]),
    ]
    with EverydayClaimEffectEnv(turns, surface="telegram", tool_names=["send_message_to_telegram"]) as env:
        outcome = env.run_turn(f"text me {text} on telegram")
        env.check(outcome, text, capability="telegram_text", mode="success")
        assert env.world.effects_for("telegram_text")[0].payload == text
