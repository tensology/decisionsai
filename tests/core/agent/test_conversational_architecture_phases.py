"""End-to-end unit & integration tests for the 3-phase conversational upgrade:

Phase 1: Sterile Cockpit + Information-Gain Entropy Guard + 10s Silent Work Budget
Phase 2: 4-Class Flight Envelope + Live Skill Linker (over all 280+ repo skills)
Phase 3: Shared Working Blackboard + IFB Split-Brain Coordinator
"""

from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from distr.core.agent.flight_envelope import (
    STERILE_STRIPPED_TOOLS,
    classify_flight_envelope,
    filter_tool_names_for_sterile_cockpit,
)
from distr.core.agent.ifb_split_brain import plan_voice_turn
from distr.core.agent.live_skill_linker import (
    LiveSkillLinker,
    format_linked_skills_block,
    link_skills_for_turn,
)
from distr.core.agent.loop_guard import (
    ReadLoopGuard,
    observe_tool_results,
    silent_budget_instruction,
)
from distr.core.agent.shared_blackboard import (
    clear_shared_blackboard,
    get_shared_blackboard,
)
from distr.core.agent.skill_awareness import get_agent_context, get_dynamic_skill_context


# ---------------------------------------------------------------------------
# Phase 1: Sterile Cockpit, Entropy Guard, 10s Silent Work Budget
# ---------------------------------------------------------------------------


def test_sterile_cockpit_strips_execute_code_on_conversational_recall() -> None:
    tools = ["memory_search", "execute_code", "build_tool", "smart_open", "request_tool"]
    prompt = "It doesn't mention the four axes. What was it? Speed. There were four. It was in the article."
    filtered = filter_tool_names_for_sterile_cockpit(tools, prompt, is_voice=True)
    assert "execute_code" not in filtered
    assert "build_tool" not in filtered
    assert "memory_search" in filtered
    assert "request_tool" in filtered


def test_sterile_cockpit_allows_execute_code_when_explicitly_requested() -> None:
    tools = ["memory_search", "execute_code", "request_tool"]
    prompt = "Run a python script to calculate compound interest for 5 years"
    filtered = filter_tool_names_for_sterile_cockpit(tools, prompt, is_voice=True)
    assert "execute_code" in filtered


def test_sterile_cockpit_respects_kill_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DECISIONS_STERILE_COCKPIT_ENABLED", "false")
    tools = ["memory_search", "execute_code", "build_tool"]
    filtered = filter_tool_names_for_sterile_cockpit(tools, "What were the four axes?", is_voice=True)
    assert set(filtered) == set(tools)


def test_entropy_guard_stops_after_two_consecutive_error_or_empty_results() -> None:
    guard = ReadLoopGuard.for_chat()
    assert guard.observe("memory_search", {"query": "four axes"}) == ""
    assert guard.observe_result("memory_search", "No results found", is_error=False) == ""
    assert guard.observe("execute_code", {"code": "grep axes"}) == ""
    verdict = guard.observe_result("execute_code", "Error: file not found", is_error=True)
    assert verdict == "stop"
    assert guard.tripped is True
    assert "no new information" in guard.reason


def test_entropy_guard_resets_when_tool_discovers_new_facts() -> None:
    guard = ReadLoopGuard.for_chat()
    assert guard.observe_result("memory_search", "No matches", is_error=False) == ""
    assert guard.consecutive_no_gain == 1
    assert (
        guard.observe_result(
            "memory_search",
            "Article notes: the four axes are Speed, Reliability, Autonomy, and Cost.",
            is_error=False,
        )
        == ""
    )
    assert guard.consecutive_no_gain == 0
    assert guard.tripped is False


def test_silent_work_budget_trips_after_10_seconds() -> None:
    guard = ReadLoopGuard.for_chat()
    t0 = guard.started_monotonic
    guard.observe("memory_search", {"query": "four axes"})
    assert guard.check_silent_budget(now_monotonic=t0 + 4.0) == ""
    verdict = guard.check_silent_budget(now_monotonic=t0 + 11.2)
    assert verdict == "silent_budget"
    assert guard.silent_budget_tripped is True
    msg = silent_budget_instruction(guard)
    assert "SILENT WORK BUDGET" in msg
    assert "clarifying question" in msg


def test_observe_tool_results_helper_detects_silent_budget_and_errors() -> None:
    guard = ReadLoopGuard.for_chat()
    guard.observe("execute_code", {"code": "print(1)"})
    messages = [
        {"role": "tool", "name": "execute_code", "content": "Error: ModuleNotFoundError"},
        {"role": "tool", "name": "execute_code", "content": "Error: FileNotFoundError"},
    ]
    assert observe_tool_results(guard, messages, last_n=2) == "stop"

    guard2 = ReadLoopGuard.for_chat()
    guard2.observe("memory_search", {"query": "axes"})
    messages2 = [
        {"role": "tool", "name": "memory_search", "content": "Found partial note about speed axis"},
    ]
    assert (
        observe_tool_results(guard2, messages2, last_n=1, now_monotonic=guard2.started_monotonic + 12.0)
        == "silent_budget"
    )


def test_openai_compat_apply_read_loop_guard_handles_silent_budget() -> None:
    from distr.core.agent.services.llm.openai_compat import OpenAICompatibleLLMService

    guard = ReadLoopGuard.for_chat()
    guard.started_monotonic = time.monotonic() - 15.0
    fake_service = SimpleNamespace(
        SERVICE_NAME="TestLLM",
        _messages=[{"role": "tool", "name": "memory_search", "content": "Found partial snippet"}],
        _read_loop_stopped=None,
    )
    calls = [{"function": {"name": "memory_search", "arguments": '{"query": "axes"}'}}]
    result = OpenAICompatibleLLMService._apply_read_loop_guard(
        fake_service, guard, calls, [{"type": "function"}]
    )
    assert result is None
    assert fake_service._read_loop_stopped
    assert "SILENT WORK BUDGET" in fake_service._messages[-1]["content"]


# ---------------------------------------------------------------------------
# Phase 2: 4-Class Flight Envelope & Live Skill Linker
# ---------------------------------------------------------------------------


def test_flight_envelope_classifies_all_four_lanes_and_hysteresis() -> None:
    a = classify_flight_envelope("What were the four axes from that article?", is_voice=True)
    assert a.flight_class == "class_a_chat"
    assert a.sterile_cockpit is True
    assert a.allow_execute_code is False

    b = classify_flight_envelope("Check my calendar for tomorrow afternoon", is_voice=True)
    assert b.flight_class == "class_b_tactical"
    assert b.sterile_cockpit is True

    c = classify_flight_envelope("Do a deep dive research on what people say about DecisionsAI competitors", is_voice=True)
    assert c.flight_class == "class_c_specialist"
    assert c.recommended_specialist == "Oracle"

    d = classify_flight_envelope("Fix the bug in the sidebar and run pytest", is_voice=True)
    assert d.flight_class == "class_d_development"
    assert d.handoff_to_development is True
    assert d.recommended_specialist == "Atlas"

    # Hysteresis keeps follow-up engineering statements latched in Class D
    latched = classify_flight_envelope(
        "Also update the header alignment on mobile views",
        is_voice=True,
        active_dev_context=True,
        dev_hysteresis_turns=2,
    )
    assert latched.flight_class == "class_d_development"
    assert latched.latched_by_hysteresis is True


def test_live_skill_linker_indexes_repo_skills_and_links_surgically() -> None:
    linker = LiveSkillLinker()
    assert linker.skill_count >= 100  # repo has 280+ skills

    matches = link_skills_for_turn("Can you run an SEO audit on our landing page?", max_skills=2)
    assert 1 <= len(matches) <= 2
    assert any("seo" in m.name.lower() or "audit" in m.name.lower() for m in matches)

    block = format_linked_skills_block(matches)
    assert "Matched Skills For This Turn" in block

    ctx = get_dynamic_skill_context("Run playwright webapp testing on the checkout flow")
    assert "Matched Skills For This Turn" in ctx
    full_ctx = get_agent_context("Run playwright webapp testing on the checkout flow")
    assert "Matched Skills For This Turn" in full_ctx


# ---------------------------------------------------------------------------
# Phase 3: Shared Working Blackboard & IFB Split-Brain Coordinator
# ---------------------------------------------------------------------------


def test_shared_blackboard_pub_sub_and_whisper_flow() -> None:
    session_id = "test_bb_session_1"
    clear_shared_blackboard(session_id)
    board = get_shared_blackboard(session_id)
    board.update_browser_context(["Ostro: changelog", "Ecommerce, Data Extraction"])

    received: list[str] = []

    def oracle_worker(entry, bb):
        if entry.target_agent == "Oracle":
            received.append(entry.content)
            bb.post_fact(
                "The four axes are Speed, Quality, Cost, and Autonomy.",
                author="Oracle",
                resolves_unknown_id=entry.id,
                whisper_to_host=True,
            )

    board.subscribe("unknown", oracle_worker)
    unk = board.post_unknown("What were the four axes from the article?", target_agent="Oracle")

    assert received == ["What were the four axes from the article?"]
    assert not board.open_unknowns()
    assert len(board.verified_facts()) == 1
    whispers = board.drain_whispers()
    assert len(whispers) == 1
    assert "Speed, Quality, Cost, and Autonomy" in whispers[0].content
    assert board.drain_whispers() == []
    rendered = board.render_for_prompt()
    assert "Ostro: changelog" in rendered
    assert "Speed, Quality, Cost, and Autonomy" in rendered
    clear_shared_blackboard(session_id)


def test_ifb_split_brain_plans_specialist_and_development_bridges_and_drains_whispers() -> None:
    session_id = "test_ifb_session_1"
    clear_shared_blackboard(session_id)
    board = get_shared_blackboard(session_id)

    # 1. Specialist consult dispatches asynchronously and returns an immediate <1s spoken bridge
    plan_c = plan_voice_turn(
        session_id,
        "Research what people say about voice agent architectures in the last 30 days",
        is_voice=True,
        browser_tabs=["DecisionsAI", "Ostro: changelog"],
    )
    assert plan_c.flight.flight_class == "class_c_specialist"
    assert plan_c.async_dispatched is True
    assert "Oracle" in plan_c.immediate_bridge
    assert plan_c.blackboard_entry is not None

    # 2. Oracle finishes in background and whispers back to Hayley's earpiece
    board.post_fact(
        "Top finding: split-brain voice + async workers cut p95 latency by 6x.",
        author="Oracle",
        resolves_unknown_id=plan_c.blackboard_entry.id,
        whisper_to_host=True,
    )

    # 3. Next conversational turn drains the whisper directly into Hayley's prompt context
    plan_a = plan_voice_turn(session_id, "Did Oracle find anything yet?", is_voice=True)
    assert plan_a.flight.flight_class == "class_a_chat"
    assert len(plan_a.whispers) == 1
    assert "IFB Earpiece Updates" in plan_a.prompt_injection
    assert "cut p95 latency by 6x" in plan_a.prompt_injection

    # 4. Engineering request promotes cleanly to Development (Atlas)
    plan_d = plan_voice_turn(
        session_id,
        "Fix the bug in loop_guard.py and run pytest",
        is_voice=True,
    )
    assert plan_d.flight.flight_class == "class_d_development"
    assert plan_d.async_dispatched is True
    assert "Atlas" in plan_d.immediate_bridge
    assert len(board.active_dev_jobs()) == 1

    clear_shared_blackboard(session_id)


def test_openai_compat_apply_split_brain_plan_injects_context_and_whispers() -> None:
    from distr.core.agent.services.llm.openai_compat import OpenAICompatibleLLMService

    session_id = "test_openai_split_brain_1"
    clear_shared_blackboard(session_id)
    board = get_shared_blackboard(session_id)
    board.post_fact("The four axes are Speed, Quality, Cost, and Autonomy.", author="Oracle", whisper_to_host=True)

    fake_service = SimpleNamespace(_speaker_enabled=True, _last_split_brain_plan=None)
    base_messages = [
        {"role": "system", "content": "You are Hayley."},
        {"role": "user", "content": "Can you run an SEO audit on our site?"},
    ]
    enriched, plan = OpenAICompatibleLLMService._apply_split_brain_plan(
        fake_service, base_messages, session_id, "Can you run an SEO audit on our site?"
    )
    assert plan is not None
    assert len(enriched) == 3
    injected = enriched[1]["content"]
    assert "FLIGHT ENVELOPE" in injected
    assert "IFB Earpiece Updates" in injected
    assert "Speed, Quality, Cost, and Autonomy" in injected
    assert "Matched Skills For This Turn" in injected
    clear_shared_blackboard(session_id)


def test_blackboard_workers_oracle_and_atlas_and_auto_dispatch(monkeypatch: pytest.MonkeyPatch) -> None:
    from distr.core.agent.blackboard_workers import (
        attach_default_workers,
        is_ifb_auto_bridge_enabled,
    )

    session_id = "test_workers_session_1"
    clear_shared_blackboard(session_id)
    board = get_shared_blackboard(session_id)
    board.update_browser_context(["Ostro: changelog"])

    assert attach_default_workers(board, run_sync=True) is True
    assert attach_default_workers(board, run_sync=True) is False  # idempotent

    # Oracle handles unknown synchronously in test mode and whispers back
    board.post_unknown("What were the four axes?", target_agent="Oracle")
    whispers = board.drain_whispers()
    assert len(whispers) == 1
    assert whispers[0].author == "Oracle"
    assert "Ostro: changelog" in whispers[0].content

    # Atlas defaults to drafting a confirmation card
    monkeypatch.delenv("DECISIONS_AUTO_DISPATCH_DEV", raising=False)
    board.post_dev_job("Fix loop_guard.py", target_agent="Atlas", metadata={"skills": ["tdd"]})
    w_draft = board.drain_whispers()
    assert len(w_draft) == 1
    assert "drafted a Development handoff" in w_draft[0].content

    # With DECISIONS_AUTO_DISPATCH_DEV=true, Atlas dispatches directly
    monkeypatch.setenv("DECISIONS_AUTO_DISPATCH_DEV", "true")
    board.post_dev_job("Fix styles.css", target_agent="Atlas")
    w_auto = board.drain_whispers()
    assert len(w_auto) == 1
    assert "dispatched Development workstream" in w_auto[0].content

    monkeypatch.setenv("DECISIONS_IFB_AUTO_BRIDGE", "true")
    assert is_ifb_auto_bridge_enabled() is True
    clear_shared_blackboard(session_id)


def test_speculative_prefetcher_hits_on_match_and_flushes_on_pivot() -> None:
    from distr.core.agent.speculative_prefetch import SpeculativePrefetcher

    pf = SpeculativePrefetcher(min_words=4, debounce_sec=0.0, ttl_sec=15.0, min_overlap=0.6)

    # Text-only turns skip speculative prefetch by default
    assert pf.on_partial_transcript("s1", "Can you run an SEO audit on our site", is_voice=False) is None

    # Voice partial prefetches flight + linked skills
    pkt = pf.on_partial_transcript(
        "s1",
        "Can you run an SEO audit on our landing page",
        is_voice=True,
        now_monotonic=100.0,
    )
    assert pkt is not None
    assert pkt.flight.flight_class == "class_c_specialist"

    # Matching final transcript hits cache
    hit = pf.consume_warm_context(
        "s1",
        "Can you run an SEO audit on our landing page today?",
        now_monotonic=101.0,
    )
    assert hit is not None
    assert pf.hits == 1

    # Pivoted final transcript flushes cleanly
    pf.on_partial_transcript(
        "s2",
        "Check my calendar for tomorrow morning meetings",
        is_voice=True,
        now_monotonic=200.0,
    )
    miss = pf.consume_warm_context(
        "s2",
        "Actually fix the bug in loop_guard.py and run pytest",
        now_monotonic=201.0,
    )
    assert miss is None
    assert pf.flushes == 1
