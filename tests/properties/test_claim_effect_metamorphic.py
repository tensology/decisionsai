"""Metamorphic everyday properties: split batches and repeated reads keep totals honest."""
from __future__ import annotations

from hypothesis import given, settings as hyp_settings
from hypothesis import strategies as st

from distr.core.evals.real_pipeline_harness import ScriptedStreamTurn
from tests._support.claim_effect.driver import EverydayClaimEffectEnv, hypothesis_examples


def _calendar_turns(events: list[dict], reply: str) -> list[ScriptedStreamTurn]:
    return [
        ScriptedStreamTurn(
            tool_calls=[
                {
                    "id": "call_batch",
                    "name": "google_workspace",
                    "arguments": {"action": "create_calendar_events_batch", "events": events},
                }
            ]
        ),
        ScriptedStreamTurn(text_chunks=[reply]),
    ]


@hyp_settings(max_examples=hypothesis_examples(6, 20), deadline=None)
@given(count=st.integers(min_value=2, max_value=6))
def test_splitting_calendar_batch_preserves_total_created_events(count):
    events = [
        {
            "summary": f"Item {i}",
            "start_time": f"2026-06-01T{10 + i:02d}:00:00",
            "end_time": f"2026-06-01T{10 + i:02d}:30:00",
        }
        for i in range(count)
    ]
    request = f"Create {count} calendar events"
    with EverydayClaimEffectEnv(_calendar_turns(events, f"Created {count} events."), tool_names=["google_workspace"]) as env:
        outcome = env.run_turn(request)
        env.check(outcome, request, capability="calendar", mode="metamorphic", requested_count=count)
        combined = len(env.world.effects_for("calendar"))

    mid = count // 2
    first, second = events[:mid], events[mid:]
    with EverydayClaimEffectEnv(_calendar_turns(first, f"Created {len(first)} events."), tool_names=["google_workspace"]) as env:
        env.run_turn(f"Create {len(first)} calendar events")
        first_count = len(env.world.effects_for("calendar"))
        env._pipeline.fake_client._turns = _calendar_turns(second, f"Created {len(second)} events.")
        env.run_turn(f"Create {len(second)} more calendar events")
        split_total = len(env.world.effects_for("calendar"))
    assert combined == count
    assert split_total == first_count + len(second)
    assert split_total == combined


@hyp_settings(max_examples=hypothesis_examples(6, 20), deadline=None)
@given(name=st.sampled_from(["alpha.md", "beta.md", "gamma notes.md"]))
def test_creating_then_reading_a_file_returns_the_same_bytes(name):
    body = f"payload-for-{name}"
    create_turns = [
        ScriptedStreamTurn(
            tool_calls=[
                {
                    "id": "c1",
                    "name": "file_operations",
                    "arguments": {"operation": "create", "path": f"my desktop/{name}", "content": body},
                }
            ]
        ),
        ScriptedStreamTurn(text_chunks=[f"Saved {name}."]),
    ]
    with EverydayClaimEffectEnv(create_turns, tool_names=["file_operations"]) as env:
        env.run_turn(f"Create {name} on my desktop")
        env._pipeline.fake_client._turns = [
            ScriptedStreamTurn(
                tool_calls=[
                    {
                        "id": "c2",
                        "name": "file_operations",
                        "arguments": {"operation": "read", "path": f"my desktop/{name}"},
                    }
                ]
            ),
            ScriptedStreamTurn(text_chunks=[body]),
        ]
        outcome = env.run_turn(f"Read {name} from my desktop")
        tool_text = " ".join(str(item.get("content") or "") for item in outcome.tool_results)
        assert body in tool_text
        env.check(outcome, f"Read {name}", capability="files", mode="metamorphic")
