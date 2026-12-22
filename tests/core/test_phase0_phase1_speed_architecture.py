"""Phase 0 + Phase 1 Speed Architecture Verification Suite.

Verifies:
1. Phase 0: TurnWaterfall monotonic timings, KV prefix hash tracking, provider usage
   cache-hit calculations, and compact UI pill formatting.
2. Phase 1 (WS-2.1): Copy-on-write SettingsSnapshot cache hit accounting, mutation
   isolation, save_settings_to_db invalidation, and external SQLite write detection.
3. Phase 1 (WS-1): Frozen core tool prefix + CallDomainTool dispatcher + trailing
   <turn_context> schema hints + static system message compilation across OpenAI,
   OpenRouter, and Anthropic (3-breakpoint rolling history cache) with zero extra
   wire keys and full guard enforcement on unwrapped domain tools.
4. Phase 1 (WS-3): Shared HTTP keep-alive client pool attachment, mock signature
   safety, and parallel asyncio.gather execution of consecutive read-safe tools
   with strict deterministic message ordering and serialized mutators.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.agent.services.llm.kv_prompt_compiler import (
    FROZEN_CORE_TOOL_NAMES,
    build_domain_tool_hints_block,
    compile_anthropic_turn_for_kv_cache,
    compile_openai_messages_for_kv_cache,
    compute_kv_prefix_hash,
    is_kv_frozen_tools_enabled,
    select_frozen_and_hinted_tools,
    strip_internal_system_keys,
    unwrap_domain_tool_call,
    unwrap_openai_tool_calls_view,
)
from distr.core.agent.services.llm.openai_compat import OpenAICompatibleLLMService
from distr.core.agent.services.llm.providers.anthropic import convert_tools_to_anthropic_format
from distr.core.agent.services.llm.tool_concurrency import (
    ToolWaveItem,
    is_concurrent_read_safe,
    partition_into_execution_waves,
)
from distr.core.agent.services.llm.tool_format import convert_tools_to_openai_format
from distr.core.agent.tools.call_domain_tool import CallDomainTool
from distr.core.agent.tools.loader import TOOL_DESCRIPTIONS, TOOL_REGISTRY
from distr.core.agent.tools.request_tool import RequestToolTool
from distr.core.db import Base
from distr.core.turn_runtime.http_pool import (
    build_sdk_client_with_pool,
    get_shared_async_http_client,
)
from distr.core.turn_runtime.waterfall import (
    TurnWaterfall,
    get_recent_waterfalls,
    latest_waterfall,
    remember_and_compare_prefix,
    reset_waterfalls,
)
import distr.core.utils as core_utils


# ---------------------------------------------------------------------------
# Phase 0: TurnWaterfall Telemetry
# ---------------------------------------------------------------------------


def test_turn_waterfall_records_stages_kv_hit_pct_and_pill():
    reset_waterfalls()
    now = [10.0]
    wf = TurnWaterfall(
        chat_id=77,
        provider="Anthropic",
        model="claude-sonnet-5-5",
        clock=lambda: now[0],
    )
    wf.mark_submitted()
    now[0] = 10.004
    wf.mark_context_ready()
    now[0] = 10.005
    wf.mark_llm_request_sent()
    now[0] = 10.195
    wf.mark_llm_first_token()

    prev, matched = remember_and_compare_prefix("Anthropic", "claude-sonnet-5-5", 77, "sha_abc")
    assert prev is None and matched is None
    prev2, matched2 = remember_and_compare_prefix("Anthropic", "claude-sonnet-5-5", 77, "sha_abc")
    assert prev2 == "sha_abc" and matched2 is True

    wf.record_kv_prefix(
        "sha_abc",
        frozen_tool_count=12,
        hinted_domain_tool_count=4,
        previous_prefix_sha256=prev2,
    )
    wf.record_provider_usage(
        input_tokens=200,
        cache_read_tokens=4800,
        cache_creation_tokens=0,
        output_tokens=95,
    )
    wf.record_tool_wave(["memory_search", "system_info", "planning"], parallel=True, duration_ms=42.4)
    now[0] = 10.350
    snap = wf.finish()

    assert snap["context_build_ms"] == 4.0
    assert snap["llm_ttft_ms"] == 190.0
    assert snap["kv_cache_hit_pct"] == 96.0
    assert snap["parallel_tool_calls"] == 3
    assert snap["total_tool_calls"] == 3
    assert snap["prefix_matched_previous_turn"] is True
    pill = wf.format_pill()
    assert "TTFT 190ms" in pill
    assert "KV 96%" in pill
    assert "3x parallel" in pill
    assert latest_waterfall() == snap
    assert len(get_recent_waterfalls()) == 1


# ---------------------------------------------------------------------------
# Phase 1 (WS-2.1): Copy-on-Write SettingsSnapshot Cache
# ---------------------------------------------------------------------------


def test_settings_cow_snapshot_avoids_db_storms_isolates_mutations_and_detects_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_file = tmp_path / "settings_test.db"
    engine = create_engine(f"sqlite:///{db_file}")
    Base.metadata.create_all(engine)
    TestSession = sessionmaker(bind=engine)

    monkeypatch.setattr(core_utils, "Session", TestSession)
    core_utils.invalidate_settings_cache()

    core_utils.save_settings_to_db(
        {
            "accepted_eula": True,
            "openai_key": "sk-secret-alpha",
            "llm_provider": "anthropic",
            "connected_accounts": [{"provider": "gmail", "access_token": "tok-1"}],
        }
    )

    before = core_utils.get_settings_cache_stats()
    first = core_utils.load_settings_from_db()
    assert first["openai_key"] == "sk-secret-alpha"
    assert first["connected_accounts"][0]["access_token"] == "tok-1"

    # Mutate returned dict and nested list in place -> must NEVER poison snapshot
    first["openai_key"] = "MUTATED_IN_CALLER"
    first["connected_accounts"].append({"provider": "rogue", "access_token": "bad"})

    for _ in range(25):
        again = core_utils.load_settings_from_db()
        snap = core_utils.load_settings_snapshot()
        assert again["openai_key"] == "sk-secret-alpha"
        assert len(again["connected_accounts"]) == 1
        assert snap["llm_provider"] == "anthropic"

    after = core_utils.get_settings_cache_stats()
    assert (after["db_loads"] - before["db_loads"]) == 1
    assert (after["hits"] - before["hits"]) == 50

    # Read-only snapshot rejects direct mutation
    with pytest.raises(TypeError):
        core_utils.load_settings_snapshot()["llm_provider"] = "openai"  # type: ignore[index]

    # Saving settings bumps shared revision and reflects immediately
    core_utils.save_settings_to_db({"llm_provider": "openrouter"})
    assert core_utils.load_settings_snapshot()["llm_provider"] == "openrouter"

    # External out-of-band SQLite write (without save_settings_to_db) also invalidates via mtime/size
    time.sleep(0.005)
    with sqlite3.connect(str(db_file)) as raw_conn:
        raw_conn.execute("UPDATE settings SET llm_provider = 'groq'")
        raw_conn.commit()
    assert core_utils.load_settings_from_db()["llm_provider"] == "groq"
    engine.dispose()


# ---------------------------------------------------------------------------
# Phase 1 (WS-1): Frozen KV Tool/System Prefix & CallDomainTool Unwrapping
# ---------------------------------------------------------------------------


def test_call_domain_tool_registered_and_unwraps_cleanly():
    assert "CallDomainTool" in TOOL_REGISTRY
    assert "CallDomainTool" in TOOL_DESCRIPTIONS
    assert "call_domain_tool" in FROZEN_CORE_TOOL_NAMES

    cdt = CallDomainTool()
    norm = cdt.normalize_tool_args(
        {"name": "kanban_ticket", "arguments": '{"action": "list"}', "project_id": 9}
    )
    assert norm == {
        "tool_name": "kanban_ticket",
        "arguments": {"action": "list", "project_id": 9},
    }

    target, inner, wire = unwrap_domain_tool_call(
        "call_domain_tool",
        {
            "tool_name": "google_workspace",
            "arguments": {"action": "gmail_search", "query": "from:northwind"},
            "last_user_message": "check gmail",
        },
    )
    assert target == "google_workspace"
    assert wire == "call_domain_tool"
    assert inner["action"] == "gmail_search"
    assert inner["query"] == "from:northwind"
    assert inner["last_user_message"] == "check gmail"

    view = unwrap_openai_tool_calls_view(
        [
            {
                "id": "tc_1",
                "type": "function",
                "function": {
                    "name": "call_domain_tool",
                    "arguments": json.dumps(
                        {"tool_name": "screenshot_analyzer", "arguments": {"execute_action": True}}
                    ),
                },
            }
        ]
    )
    assert view[0]["function"]["name"] == "screenshot_analyzer"
    assert json.loads(view[0]["function"]["arguments"]) == {"execute_action": True}


def test_kv_prefix_stays_100_percent_identical_across_diverse_turns_openai_and_anthropic():
    core_tools = [
        CallDomainTool(),
        RequestToolTool(),
        SimpleNamespace(name="smart_open", description="Open apps and URLs."),
        SimpleNamespace(name="memory_search", description="Search memory."),
        SimpleNamespace(name="update_steps", description="Update live checklist."),
    ]
    dom_gmail = SimpleNamespace(name="google_workspace", description="Search and read Gmail.")
    dom_kanban = SimpleNamespace(name="kanban_ticket", description="Manage Kanban tickets.")
    dom_files = SimpleNamespace(name="file_operations", description="Read and search files.")

    tools_dict = {t.name: t for t in [*core_tools, dom_gmail, dom_kanban, dom_files]}

    turns = [
        ("How many Gmail emails from Northwind?", [dom_gmail], "Desktop: Mail.app | 10:01:02"),
        ("Give me a quick summary of Kanban tickets", [dom_kanban], "Desktop: Chrome | 10:01:19"),
        ("Find budget.xlsx in Downloads", [dom_files], "Desktop: Finder | 10:01:47"),
        ("What about the second one?", [dom_files, dom_kanban], "Desktop: Finder | 10:02:03"),
    ]

    openai_prefixes: list[str] = []
    anthropic_prefixes: list[str] = []

    for idx, (user_msg, turn_domain_tools, dynamic_desktop) in enumerate(turns):
        svc = SimpleNamespace(
            _tools=list(tools_dict.values()),
            _tools_dict=tools_dict,
            _sticky_tool_names=set(),
            _get_filtered_tools=lambda _m, dt=turn_domain_tools: [*core_tools, *dt],
            _cap_provider_tools=lambda tools, _m: list(tools),
        )
        assert is_kv_frozen_tools_enabled(svc) is True
        frozen, hinted, all_eff = select_frozen_and_hinted_tools(svc, user_msg)
        assert [t.name for t in frozen] == sorted(t.name for t in core_tools)
        assert {t.name for t in hinted} == {t.name for t in turn_domain_tools}
        assert len(all_eff) == len(core_tools) + len(turn_domain_tools)

        hints_block = build_domain_tool_hints_block(hinted)
        for dt in turn_domain_tools:
            assert dt.name in hints_block

        # 1) OpenAI-compatible compilation
        openai_tools = convert_tools_to_openai_format(frozen)
        sys_msg = {
            "role": "system",
            "content": f"FROZEN_PERSONA_AND_RULES\n\n{dynamic_desktop}",
            "static_prefix": "FROZEN_PERSONA_AND_RULES",
            "dynamic_suffix": dynamic_desktop,
        }
        raw_messages = [
            sys_msg,
            {"role": "user", "content": "Earlier turn"},
            {"role": "assistant", "content": "Earlier answer"},
            {"role": "user", "content": user_msg},
        ]
        brevity = "Be concise." if "quick" in user_msg else ""
        compiled_oa, static_oa = compile_openai_messages_for_kv_cache(
            raw_messages,
            domain_tool_hints=hints_block,
            brevity_instruction=brevity,
        )
        wire_oa = strip_internal_system_keys(compiled_oa)
        assert set(wire_oa[0].keys()) == {"role", "content"}
        assert wire_oa[0]["content"] == "FROZEN_PERSONA_AND_RULES"
        assert dynamic_desktop not in wire_oa[0]["content"]
        assert "<turn_context>" in wire_oa[-1]["content"]
        assert dynamic_desktop in wire_oa[-1]["content"]
        for dt in turn_domain_tools:
            assert dt.name in wire_oa[-1]["content"]
        if brevity:
            assert brevity in wire_oa[-1]["content"]
            assert brevity not in wire_oa[0]["content"]
        # Raw user message dict was not mutated in place
        assert "<turn_context>" not in raw_messages[-1]["content"]

        openai_prefixes.append(compute_kv_prefix_hash(openai_tools, static_oa))

        # 2) Anthropic 3-breakpoint compilation
        anth_tools = convert_tools_to_anthropic_format(frozen)
        anth_history = [
            {"role": "user", "content": "Turn 0 question"},
            {"role": "assistant", "content": "Turn 0 reply"},
            {"role": "user", "content": user_msg},
        ]
        c_sys, c_msgs, c_tools, static_anth = compile_anthropic_turn_for_kv_cache(
            sys_msg,
            anth_history,
            anth_tools,
            domain_tool_hints=hints_block,
            cache_control={"type": "ephemeral", "ttl": "1h"},
        )
        assert isinstance(c_sys, list) and len(c_sys) == 1
        assert c_sys[0]["text"] == "FROZEN_PERSONA_AND_RULES"
        assert c_sys[0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
        assert c_tools is not None and "cache_control" in c_tools[-1]
        # Rolling history breakpoint on messages[-2]
        assert isinstance(c_msgs[-2]["content"], list)
        assert "cache_control" in c_msgs[-2]["content"][-1]
        assert "<turn_context>" in c_msgs[-1]["content"]
        anthropic_prefixes.append(compute_kv_prefix_hash(c_tools, static_anth))

    assert len(set(openai_prefixes)) == 1
    assert len(set(anthropic_prefixes)) == 1


# ---------------------------------------------------------------------------
# Phase 1 (WS-3): Parallel Read-Safe Tool Wave Execution & Dispatcher Loop
# ---------------------------------------------------------------------------


def test_tool_concurrency_wave_partitioning_separates_reads_and_mutations():
    assert is_concurrent_read_safe("memory_search", {"query": "speed"}) is True
    assert is_concurrent_read_safe("file_operations", {"action": "read", "path": "a.txt"}) is True
    assert is_concurrent_read_safe("file_operations", {"action": "delete", "path": "a.txt"}) is False
    assert is_concurrent_read_safe("kanban_ticket", {"action": "list"}) is True
    assert is_concurrent_read_safe("kanban_ticket", {"action": "create", "title": "x"}) is False
    assert is_concurrent_read_safe("base_jump_act", {"commands": ["check active tab"]}) is True
    assert is_concurrent_read_safe("base_jump_act", {"commands": ["click Save button"]}) is False
    assert is_concurrent_read_safe("mouse_movement", {"x": 10, "y": 20}) is False

    items = [
        ToolWaveItem(0, "p0", "memory_search", True),
        ToolWaveItem(1, "p1", "system_info", True),
        ToolWaveItem(2, "p2", "file_operations", False),  # write barrier
        ToolWaveItem(3, "p3", "planning", True),
        ToolWaveItem(4, "p4", "terminal_overview", True),
    ]
    waves = partition_into_execution_waves(items)
    assert [[w.index for w in wave] for wave in waves] == [[0, 1], [2], [3, 4]]


def test_openai_compat_executes_parallel_read_waves_and_unwraps_call_domain_tool(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("distr.core.agent.tool_audit.record_tool_start", lambda *a, **k: None)
    monkeypatch.setattr("distr.core.agent.tool_audit.record_tool_execution", lambda *a, **k: None)

    class _SlowReadTool:
        def __init__(self, name: str, delay_s: float = 0.08):
            self.name = name
            self.delay_s = delay_s
            self.concurrent_read_safe = True

        def _run(self, **kwargs) -> str:
            time.sleep(self.delay_s)
            return f"{self.name}:ok:{kwargs.get('tag', '')}"

    class _MutatingDomainTool:
        name = "kanban_ticket"
        concurrent_read_safe = False

        def _run(self, **kwargs) -> str:
            time.sleep(0.02)
            return f"mutated:{kwargs.get('action')}:{kwargs.get('ticket_id')}"

    t_mem = _SlowReadTool("memory_search", 0.08)
    t_sys = _SlowReadTool("system_info", 0.08)
    t_plan = _SlowReadTool("planning", 0.08)
    t_kanban = _MutatingDomainTool()
    t_cdt = CallDomainTool()

    svc = OpenAICompatibleLLMService.__new__(OpenAICompatibleLLMService)
    svc._tools_dict = {
        "memory_search": t_mem,
        "system_info": t_sys,
        "planning": t_plan,
        "kanban_ticket": t_kanban,
        "call_domain_tool": t_cdt,
    }
    svc._messages = [{"role": "user", "content": "Check memory, system, plan, then update ticket 42"}]
    svc.chat_manager = None
    svc.event_queue = None
    svc._is_telegram_request = False
    svc._run_progress_watch = None
    svc._active_waterfall = TurnWaterfall(provider="OpenAI", model="gpt-6.2-sol")
    svc._tickets_verified_since_last_user = lambda: True
    svc._rewrite_tool_for_intent = lambda name, args, _msg: (name, args)
    svc._tool_intent_block_reason = lambda *a, **k: ""
    svc._normalize_tool_kwargs = lambda _tool, args: {
        k: v for k, v in dict(args).items() if k not in {"last_user_message", "is_telegram_request"}
    }
    svc._tool_execution_timeout_seconds = lambda *_: 5.0
    svc._is_verified_ticket_result = lambda *_: False

    tool_calls = [
        {
            "id": "call_0",
            "type": "function",
            "function": {"name": "memory_search", "arguments": json.dumps({"tag": "m1"})},
        },
        {
            "id": "call_1",
            "type": "function",
            "function": {"name": "system_info", "arguments": json.dumps({"tag": "s1"})},
        },
        {
            "id": "call_2",
            "type": "function",
            "function": {
                "name": "call_domain_tool",
                "arguments": json.dumps({"tool_name": "planning", "arguments": {"tag": "p1"}}),
            },
        },
        {
            "id": "call_3",
            "type": "function",
            "function": {
                "name": "call_domain_tool",
                "arguments": json.dumps(
                    {"tool_name": "kanban_ticket", "arguments": {"action": "move", "ticket_id": 42}}
                ),
            },
        },
    ]

    t0 = time.perf_counter()
    asyncio.run(svc._execute_tool_calls_with_chaining(tool_calls))
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    # Sequential execution of 3x80ms + 20ms would take >= 260ms; parallel wave 1 (~80ms) + wave 2 (~20ms) < 200ms
    assert elapsed_ms < 210.0, f"Expected parallel wave speedup (<210ms), took {elapsed_ms:.1f}ms"

    tool_msgs = [m for m in svc._messages if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in tool_msgs] == ["call_0", "call_1", "call_2", "call_3"]
    # Wire names match assistant tool_calls (call_domain_tool stays call_domain_tool on wire)
    assert [m["name"] for m in tool_msgs] == [
        "memory_search",
        "system_info",
        "call_domain_tool",
        "call_domain_tool",
    ]
    assert tool_msgs[0]["content"] == "memory_search:ok:m1"
    assert tool_msgs[1]["content"] == "system_info:ok:s1"
    assert tool_msgs[2]["content"] == "planning:ok:p1"
    assert tool_msgs[3]["content"] == "mutated:move:42"

    snap = svc._active_waterfall.finish()
    assert snap["parallel_tool_calls"] == 3
    assert len(snap["tool_waves"]) == 2
    assert snap["tool_waves"][0]["parallel"] is True
    assert snap["tool_waves"][1]["parallel"] is False


def test_http_pool_attaches_shared_client_and_respects_mock_signatures():
    async def _check():
        c1 = get_shared_async_http_client("https://api.openai.com/v1", provider="openai")
        c2 = get_shared_async_http_client("https://api.openai.com/v1/chat", provider="openai")
        assert c1 is not None and c1 is c2

        class _RealSdkStub:
            def __init__(self, api_key: str, http_client: Any = None, base_url: str | None = None):
                self.api_key = api_key
                self.http_client = http_client
                self.base_url = base_url

        built = build_sdk_client_with_pool(
            _RealSdkStub, provider="openai", api_key="k1", base_url="https://api.openai.com/v1"
        )
        assert built.http_client is c1

        # Narrow test double that does NOT accept http_client must not fail with TypeError
        class _NarrowDouble:
            def __init__(self, api_key: str):
                self.api_key = api_key

        narrow = build_sdk_client_with_pool(_NarrowDouble, provider="openai", api_key="k2")
        assert narrow.api_key == "k2"

    asyncio.run(_check())
