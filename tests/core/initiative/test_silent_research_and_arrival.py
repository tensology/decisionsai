"""Tests for silent background research, arrival check-in, and chat context seeding."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from distr.core.initiative import arrival, silent_research, suggestion_store


@pytest.fixture(autouse=True)
def _reset_states():
    silent_research.reset_state()
    arrival.reset_state()
    yield
    silent_research.reset_state()
    arrival.reset_state()


def test_silent_research_skips_in_quiet_posture_or_when_disabled():
    assert silent_research.maybe_run_silent_research(
        {"initiative_level": "observe", "initiative_recommendations": True},
        context_text="Active project: DecisionsAI",
    ) is None
    assert silent_research.maybe_run_silent_research(
        {"initiative_level": "own", "initiative_recommendations": False},
        context_text="Active project: DecisionsAI",
    ) is None


def test_silent_research_stores_thought_silently_and_respects_interval(monkeypatch):
    stored = []

    def fake_add(**kw):
        row = dict(kw)
        row["id"] = len(stored) + 1
        stored.append(row)
        return row["id"]

    monkeypatch.setattr(suggestion_store, "add", fake_add)
    monkeypatch.setattr(suggestion_store, "prune", lambda: None)
    monkeypatch.setattr(suggestion_store, "recent_texts", lambda limit=12: [])
    monkeypatch.setattr(suggestion_store, "muted_kinds", lambda: [])
    monkeypatch.setattr(suggestion_store, "is_muted", lambda k: False)

    calls = {"llm": 0, "search": 0}

    def fake_llm(sys_prompt, user_prompt, settings, **kw):
        calls["llm"] += 1
        if calls["llm"] == 1:
            return (
                {
                    "should_research": True,
                    "topic": "WebRTC screen capture latency",
                    "query": "macOS ScreenCaptureKit low latency WebRTC 2026",
                    "why": "the owner is improving remote desktop streaming",
                },
                "openrouter",
                "test-model",
            )
        return (
            {
                "worthy": True,
                "confidence": 0.72,
                "kind": "research-lead",
                "text": "Worth knowing for your remote stream: ScreenCaptureKit now exposes direct hardware frame pacing that cuts jitter in half.",
                "rubric": {"impact": 4, "risk": 5, "cost": 5, "urgency": 3, "confidence": 4},
            },
            "openrouter",
            "test-model",
        )

    def fake_search(query, max_results=4):
        calls["search"] += 1
        return [
            {
                "title": "ScreenCaptureKit low latency",
                "href": "https://example.com/sck-webrtc",
                "body": "Hardware frame pacing reduces WebRTC jitter.",
            }
        ]

    settings = {
        "initiative_level": "own",
        "initiative_recommendations": True,
        "initiative_quiet_hours_start": 23,
        "initiative_quiet_hours_end": 6,
    }
    monkeypatch.setattr("distr.core.initiative.value_monitor._is_quiet_hours", lambda _s: False)

    res = silent_research.maybe_run_silent_research(
        settings,
        now=10_000.0,
        search_fn=fake_search,
        llm_fn=fake_llm,
        context_text="Active project: DecisionsAI",
    )
    assert res is not None
    assert res["kind"] == "research-lead"
    assert res["rubric"]["sources"] == ["https://example.com/sck-webrtc"]
    assert len(stored) == 1

    # Immediate second call inside the 45-minute interval is throttled.
    res2 = silent_research.maybe_run_silent_research(
        settings,
        now=10_100.0,
        search_fn=fake_search,
        llm_fn=fake_llm,
        context_text="Active project: DecisionsAI",
    )
    assert res2 is None
    assert calls["search"] == 1


def test_arrival_checkin_only_speaks_in_own_posture_after_absence(monkeypatch):
    monkeypatch.setattr("distr.core.initiative.value_monitor._is_quiet_hours", lambda _s: False)
    now = 50_000.0
    monkeypatch.setattr(
        suggestion_store,
        "recent",
        lambda limit=15, include_dismissed=False: [
            {
                "id": 77,
                "kind": "research-lead",
                "text": "Found a clean approach for low-latency WebRTC pacing.",
                "confidence": 0.72,
                "created_at": now - 600.0,
                "rubric": {"sources": ["https://example.com/sck"]},
            }
        ],
    )

    delivered = []

    # Standard (operate) must NOT speak on arrival.
    assert arrival.maybe_run_arrival_checkin(
        {"initiative_level": "operate", "initiative_recommendations": True},
        now=now,
        away_seconds=1800.0,
        deliver_fn=lambda item, s: delivered.append(item) or "spoken",
    ) is None
    assert delivered == []

    # Own outcomes with short gap (< 20 min) must NOT speak.
    assert arrival.maybe_run_arrival_checkin(
        {"initiative_level": "own", "initiative_recommendations": True},
        now=now,
        away_seconds=300.0,
        deliver_fn=lambda item, s: delivered.append(item) or "spoken",
    ) is None
    assert delivered == []

    # Own outcomes after 30 min away surfaces the top quiet research thought once.
    surfaced = arrival.maybe_run_arrival_checkin(
        {"initiative_level": "own", "initiative_recommendations": True},
        now=now,
        away_seconds=1800.0,
        deliver_fn=lambda item, s: delivered.append(item) or "spoken",
    )
    assert surfaced is not None
    assert surfaced["id"] == 77
    assert len(delivered) == 1

    # Cooldown prevents immediate repeat.
    assert arrival.maybe_run_arrival_checkin(
        {"initiative_level": "own", "initiative_recommendations": True},
        now=now + 60.0,
        away_seconds=1800.0,
        deliver_fn=lambda item, s: delivered.append(item) or "spoken",
    ) is None


def test_deliver_suggestion_seeds_active_chat_when_spoken(monkeypatch):
    from distr.core.initiative import channel_select
    from distr.core.initiative.service import helpers

    fake_chat = SimpleNamespace(id=3426)
    fake_chat_mgr = MagicMock()
    fake_chat_mgr.get_current_chat.return_value = fake_chat
    fake_svc = SimpleNamespace(chat_manager=fake_chat_mgr)

    monkeypatch.setattr(channel_select, "place", lambda *a, **kw: "spoken")
    monkeypatch.setattr("distr.core.initiative.service.get_initiative_service", lambda: fake_svc)

    placed = helpers._deliver_suggestion(
        {
            "kind": "research-lead",
            "text": "Quick angle on ScreenCaptureKit pacing.",
            "confidence": 0.78,
            "rubric": {"sources": ["https://example.com/sck"]},
        },
        {"initiative_level": "own"},
        interrupt=True,
    )
    assert placed == "spoken"
    fake_chat_mgr.add_assistant_message.assert_called_once()
    msg_text = fake_chat_mgr.add_assistant_message.call_args[0][1]
    assert "Quick angle on ScreenCaptureKit pacing." in msg_text
    assert "https://example.com/sck" in msg_text


def test_group_specialist_web_search_and_own_outcomes_dev_delegation(monkeypatch):
    from distr.core import agent_groups

    specialist = SimpleNamespace(id=501, name="Nova", role="UI/UX Design Specialist")

    # 1. web_search works for a specialist with read capability
    from distr.core import agent_capabilities

    monkeypatch.setattr(agent_capabilities, "capabilities_for", lambda aid: agent_capabilities.LIMITED)
    monkeypatch.setattr(
        "distr.core.initiative.silent_research._default_web_search",
        lambda q, max_results=5: [
            {"title": "Modern Glass UI", "href": "https://example.com/ui", "body": "Crisp tokens."}
        ],
    )
    search_out = agent_groups._execute_group_tool(
        specialist, "web_search", {"query": "glass ui tokens"}, is_orchestrator=False
    )
    assert "Modern Glass UI" in search_out
    assert "https://example.com/ui" in search_out

    # 2. delegate_to_development is blocked for specialists under Quiet (observe),
    #    and under Standard (operate) only supervised (ask-first) mode is allowed.
    monkeypatch.setattr(
        "distr.core.settings.load_settings_from_db",
        lambda: {"initiative_level": "observe"},
    )
    quiet_blocked = agent_groups._execute_group_tool(
        specialist,
        "delegate_to_development",
        {"project": "DecisionsAI", "prompt": "Polish initiative header", "autonomy_level": "supervised"},
        is_orchestrator=False,
    )
    assert "Permission denied" in quiet_blocked

    monkeypatch.setattr(
        "distr.core.settings.load_settings_from_db",
        lambda: {"initiative_level": "operate"},
    )
    blocked_out = agent_groups._execute_group_tool(
        specialist,
        "delegate_to_development",
        {"project": "DecisionsAI", "prompt": "Polish initiative header"},
        is_orchestrator=False,
    )
    assert "Permission denied" in blocked_out

    captured_prompts = []
    monkeypatch.setattr(
        "distr.core.agent.tools.system.agent_workspace_tools.delegate_to_development_work",
        lambda prompt, **kw: (
            captured_prompts.append((prompt, kw.get("autonomy_level")))
            or {
                "ok": True,
                "thread_id": 9001,
                "project_name": "DecisionsAI",
                "autonomy_level": kw.get("autonomy_level") or "orchestrate",
                "url": "/development?chat_id=9001",
            }
        ),
    )
    supervised_ok = agent_groups._execute_group_tool(
        specialist,
        "delegate_to_development",
        {"project": "DecisionsAI", "prompt": "Polish initiative header", "autonomy_level": "supervised"},
        is_orchestrator=False,
    )
    assert "Delegated to Development thread 9001" in supervised_ok
    assert "mode=supervised" in supervised_ok

    # 3. delegate_to_development succeeds in orchestrate mode under Own outcomes
    monkeypatch.setattr(
        "distr.core.settings.load_settings_from_db",
        lambda: {"initiative_level": "own"},
    )
    ok_out = agent_groups._execute_group_tool(
        specialist,
        "delegate_to_development",
        {"project": "DecisionsAI", "prompt": "Polish initiative header"},
        is_orchestrator=False,
    )
    assert "Delegated to Development thread 9001" in ok_out
    assert captured_prompts[-1] == (
        "[Delegated by Nova (UI/UX Design Specialist)]\nPolish initiative header",
        "orchestrate",
    )


def test_silent_research_routes_topic_to_matching_specialist_and_saves_memory(monkeypatch):
    stored = []
    memories = []

    monkeypatch.setattr(suggestion_store, "add", lambda **kw: (stored.append(kw) or len(stored)))
    monkeypatch.setattr(suggestion_store, "prune", lambda: None)
    monkeypatch.setattr(suggestion_store, "recent_texts", lambda limit=12: [])
    monkeypatch.setattr(suggestion_store, "muted_kinds", lambda: [])
    monkeypatch.setattr(suggestion_store, "is_muted", lambda k: False)
    monkeypatch.setattr("distr.core.initiative.value_monitor._is_quiet_hours", lambda _s: False)
    monkeypatch.setattr(
        silent_research,
        "_specialist_roster",
        lambda: [{"id": 501, "name": "Nova", "role": "UI/UX Design Specialist", "is_orchestrator": False}],
    )
    monkeypatch.setattr(
        "distr.core.memory.files.append_agent_memory",
        lambda aid, note: memories.append((aid, note)),
    )

    prompts_seen = []

    def fake_llm(sys_prompt, user_prompt, settings, **kw):
        prompts_seen.append(user_prompt)
        if len(prompts_seen) == 1:
            return (
                {
                    "should_research": True,
                    "topic": "Dark mode contrast patterns",
                    "query": "WCAG dark mode contrast tokens 2026",
                    "specialist": "Nova",
                    "why": "Matches Nova's UI/UX design role",
                },
                "openrouter",
                "test-model",
            )
        return (
            {
                "worthy": True,
                "confidence": 0.75,
                "kind": "research-lead",
                "text": "Nova noticed a cleaner contrast scale for dark dashboards.",
                "rubric": {"impact": 4, "risk": 5, "cost": 5, "urgency": 3, "confidence": 4},
            },
            "openrouter",
            "test-model",
        )

    res = silent_research.maybe_run_silent_research(
        {"initiative_level": "own", "initiative_recommendations": True},
        now=20_000.0,
        search_fn=lambda q, n=4: [{"title": "Contrast Guide", "href": "https://example.com/wcag", "body": "Tips."}],
        llm_fn=fake_llm,
        context_text="Active project: DecisionsAI",
    )
    assert res is not None
    assert "AVAILABLE SPECIALIST AGENTS:" in prompts_seen[0]
    assert "PERSPECTIVE: You are Nova (UI/UX Design Specialist)" in prompts_seen[1]
    assert res["rubric"]["specialist"] == "Nova"
    assert res["rubric"]["specialist_id"] == 501
    assert len(memories) == 1
    assert memories[0][0] == 501
    assert "Dark mode contrast patterns" in memories[0][1]
