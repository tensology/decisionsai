"""Unit tests for per-turn live local time & temporal perspective injection."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from distr.core.agent.services.llm.kv_prompt_compiler import (
    build_live_time_context,
    compile_anthropic_turn_for_kv_cache,
    compile_openai_messages_for_kv_cache,
)


def test_build_live_time_context_includes_clock_daypart_remaining_and_gap():
    sast = timezone(timedelta(hours=2), name="SAST")
    now = datetime(2026, 12, 28, 22, 11, tzinfo=sast)
    prev = now - timedelta(minutes=14)

    block = build_live_time_context(now=now, last_turn_at=prev)

    assert "[Current local time]" in block
    assert "Monday, 28 Dec 2026" in block
    assert "22:11 (10:11 PM, late evening" in block
    assert "SAST / UTC+02:00" in block
    assert "Weekday" in block
    assert "~1h 49m until midnight" in block
    assert "Time since previous message: 14 minutes ago." in block
    assert "do not announce the clock unless relevant" in block


def test_build_live_time_context_weekend_and_dayparts():
    utc = timezone.utc
    sat_morning = datetime(2026, 12, 26, 9, 5, tzinfo=utc)
    block = build_live_time_context(now=sat_morning, last_turn_at=sat_morning - timedelta(hours=2, minutes=15))

    assert "Saturday, 26 Dec 2026" in block
    assert "09:05 (9:05 AM, morning" in block
    assert "Weekend" in block
    assert "Time since previous message: 2h 15m ago." in block


def test_time_context_preserves_static_kv_system_prefix():
    sast = timezone(timedelta(hours=2), name="SAST")
    t1 = build_live_time_context(now=datetime(2026, 12, 28, 10, 0, tzinfo=sast))
    t2 = build_live_time_context(now=datetime(2026, 12, 28, 23, 10, tzinfo=sast))
    base_msgs = [
        {"role": "system", "content": "STATIC_SYS\nDYN", "static_prefix": "STATIC_SYS", "dynamic_suffix": "DYN"},
        {"role": "user", "content": "How late is it?"},
    ]

    c1, p1 = compile_openai_messages_for_kv_cache(base_msgs, time_context=t1)
    c2, p2 = compile_openai_messages_for_kv_cache(base_msgs, time_context=t2)

    assert p1 == p2 == "STATIC_SYS"
    assert c1[0]["content"] == c2[0]["content"] == "STATIC_SYS"
    assert "10:00 AM" in c1[1]["content"]
    assert "11:10 PM" in c2[1]["content"]
    assert "10:00 AM" not in c1[0]["content"]

    sys_a, msgs_a, _tools_a, pa = compile_anthropic_turn_for_kv_cache(
        base_msgs[0],
        [{"role": "user", "content": "How late is it?"}],
        [],
        time_context=t2,
        cache_control={"type": "ephemeral"},
    )
    assert pa == "STATIC_SYS"
    assert sys_a[0]["text"] == "STATIC_SYS"
    assert "11:10 PM" in msgs_a[-1]["content"]
