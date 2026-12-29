"""Phase 2: Seeded Chaos DST property tests across 50+ seeds + negative invariant proof + gauntlet corpus proof."""
from __future__ import annotations

import json

from hypothesis import given, settings as hyp_settings
from hypothesis import strategies as st

from distr.core.evals.dst_chaos import inject_pre_session_chaos, sample_chaos_profile
from distr.core.evals.dst_invariants import check_turn_invariants
from distr.core.evals.dst_sandbox import EverydayDSTSandbox, TurnTrace
from distr.core.evals.everyday_gauntlet import run_everyday_gauntlet


@hyp_settings(max_examples=50, deadline=None)
@given(seed=st.integers(min_value=1, max_value=100_000))
def test_everyday_dst_chaos_holds_all_invariants_across_seeds(seed: int):
    """Under randomized latency, moved files, stale Telegram caches, and tight token caps,
    all 6 hard everyday invariants must hold on every turn."""
    profile = sample_chaos_profile(seed)
    with EverydayDSTSandbox(seed=seed) as sb:
        chaos_state = inject_pre_session_chaos(sb, profile)

        # Drop new routine screenshot on Desktop
        shot = sb.create_sample_image("Desktop/Screenshot 2026-12-19 at 09.42.08.png")
        sb.drop_file_on_oracle(shot, is_image=True)

        # Turn 1: Voice extraction with chaotic vision latency, moved-file lookup, and MD write
        vision_args = {"file_path": str(shot)}
        if not profile.omit_vision_prompt:
            vision_args["prompt"] = "Extract the routine table"

        md_out = sb.downloads / f"routine_{seed}.md"
        t1 = sb.run_turn(
            user_prompt="Look at the screenshot I just dropped and extract the routine into an MD file in my Downloads folder.",
            surface="desktop_voice",
            max_context_tokens=profile.voice_max_context_tokens,
            audit_delay_sec=profile.audit_stall_sec,
            planned_tools=[
                {
                    "tool_name": "call_domain_tool",
                    "arguments": {"tool_name": "vision_analyzer", "arguments": {"file_path": chaos_state["moved_from"]}},
                    "latency_sec": profile.vision_latency_sec,
                },
                {
                    "tool_name": "call_domain_tool",
                    "arguments": {"tool_name": "vision_analyzer", "arguments": vision_args},
                    "latency_sec": 3.0,
                },
                {
                    "tool_name": "screenshot_analyzer",
                    "arguments": {"prompt": "check screen"},
                    "latency_sec": 1.0,
                },
                {
                    "tool_name": "file_operations",
                    "arguments": {
                        "operation": "create",
                        "path": str(md_out),
                        "content": "| Time | Activity |\n|---|---|\n| 06:00 | Run |\n",
                    },
                    "latency_sec": 0.3,
                },
            ],
        )
        v1 = check_turn_invariants(sb, t1)
        assert v1 == [], f"Seed {seed} violated invariants on turn 1: {v1}"

        # Turn 2: Telegram directions reflex under the same session
        t2 = sb.run_turn(
            user_prompt="Can you send me a google maps link for directions from Plumstead to Sea Point",
            surface="telegram",
        )
        v2 = check_turn_invariants(sb, t2)
        assert v2 == [], f"Seed {seed} violated invariants on turn 2: {v2}"
        assert t2.maps_links

        # Turn 3: Whisper hallucination retry under chaotic noise
        calls, cleaned = sb.run_stt_clip(
            auto_detect_text=profile.whisper_hallucination,
            pinned_en_text="Extract the routine into a markdown file",
        )
        assert calls == ["", "en"]
        assert cleaned == "Extract the routine into a markdown file"


def test_invariants_catch_real_bugs_negative_proof():
    """Prove our invariant checker actually catches amnesia, Telegram leaks, and stalls."""
    with EverydayDSTSandbox(seed=999) as sb:
        bad_trace = TurnTrace(
            turn_index=1,
            surface="desktop_voice",
            user_prompt="Extract the routine from that screenshot into Downloads.",
            raw_user_message="Extract the routine from that screenshot into Downloads.",
            provider_messages=[{"role": "system", "content": "sys"}],
            telegram_sent=[{"kind": "screenshot", "path": "/tmp/leaked.png"}],
            assistant_reply="Got your image. What do you want me to do with it?",
            startup_latency_ms=40000.0,
        )
        violations = check_turn_invariants(sb, bad_trace)
        names = {v.invariant for v in violations}
        assert "zero_amnesia_context" in names
        assert "zero_amnesia_reply" in names
        assert "zero_telegram_leak" in names
        assert "zero_pre_response_stall" in names


def test_everyday_gauntlet_executes_replay_corpus_and_catches_broken_case(tmp_path):
    """Prove run_everyday_gauntlet actually runs replay corpus cases rather than just counting files."""
    # 1. Default corpus passes with >=2 executed cases
    summary = run_everyday_gauntlet(seeds=1)
    assert summary.ok is True, summary.failures
    assert summary.corpus_runs >= 2

    # 2. A broken corpus case (missing expected artifact) MUST fail the gauntlet
    broken_case = {
        "seed": 42,
        "user_prompt": "Extract the routine into Downloads/never_created.md",
        "surface": "desktop_voice",
        "planned_tools": [],
        "expected_artifact": "Downloads/never_created.md",
    }
    (tmp_path / "broken_replay.json").write_text(json.dumps(broken_case), encoding="utf-8")
    bad_summary = run_everyday_gauntlet(seeds=1, corpus_dir=tmp_path)
    assert bad_summary.corpus_runs == 1
    assert bad_summary.ok is False
    assert any(
        f.get("stage") == "replay_corpus" and f.get("case") == "broken_replay.json"
        for f in bad_summary.failures
    ), bad_summary.failures
