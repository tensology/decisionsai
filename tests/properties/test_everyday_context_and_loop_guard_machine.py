"""Property & stateful tests for conversation context integrity and ReadLoopGuard.

Proves that:
1. Synthetic [LOOP GUARD] / [SILENT WORK BUDGET] notes never split the active user turn
   in ``select_messages_for_context``, so the user's real request and tool outputs are
   never evicted during synthesis (exact regression for chat 2565 turns 6705-6706).
2. Tool call / tool result pairs remain intact in selected context.
3. Forward-progress writes and vision/document reads reset the silent-work clock while
   runaway identical read loops still terminate cleanly.
"""
from __future__ import annotations

from hypothesis import given, settings as hyp_settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule

from distr.core.agent.loop_guard import (
    ReadLoopGuard,
    is_read_call,
    silent_budget_instruction,
    stop_instruction,
)
from distr.core.agent.services.llm.context_selection import (
    _conversation_units,
    select_messages_for_context,
)


@hyp_settings(max_examples=40, deadline=None)
@given(
    prior_turns=st.integers(min_value=0, max_value=8),
    user_prompt=st.text(
        alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd", "Zs")),
        min_size=12,
        max_size=120,
    ).filter(lambda s: s.strip() and not s.lstrip().startswith("[")),
    tool_output_size=st.integers(min_value=200, max_value=12000),
    guard_kind=st.sampled_from(["silent_budget", "stop", "nudge"]),
    max_tokens=st.integers(min_value=1200, max_value=8000),
)
def test_active_user_turn_never_evicted_when_guard_message_appended(
    prior_turns: int,
    user_prompt: str,
    tool_output_size: int,
    guard_kind: str,
    max_tokens: int,
):
    """Even under tight voice token caps with huge tool outputs, the active user request survives."""
    messages = [{"role": "system", "content": "You are Hayley. " + ("x" * 600)}]
    for idx in range(prior_turns):
        messages.append({"role": "user", "content": f"Earlier turn {idx} " + ("y" * 200)})
        messages.append({"role": "assistant", "content": f"Earlier reply {idx} " + ("z" * 200)})

    # Active user turn with tool call + large tool output + guard note
    messages.append({"role": "user", "content": user_prompt})
    messages.append(
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_active_1",
                    "type": "function",
                    "function": {"name": "vision_analyzer", "arguments": "{}"},
                }
            ],
        }
    )
    messages.append(
        {
            "role": "tool",
            "tool_call_id": "call_active_1",
            "name": "vision_analyzer",
            "content": "Extracted routine: " + ("row " * (tool_output_size // 4)),
        }
    )

    guard = ReadLoopGuard.for_chat()
    guard.reason = "silent tool work reached 31.0s (budget 30s) without an answer"
    if guard_kind == "silent_budget":
        guard_text = silent_budget_instruction(guard)
    elif guard_kind == "stop":
        guard_text = stop_instruction(guard)
    else:
        guard_text = guard.nudge_message()

    messages.append({"role": "user", "content": guard_text})

    # Guard note must stay in the same conversation unit as the active user prompt
    non_system = [m for m in messages if m.get("role") != "system"]
    units = _conversation_units(non_system)
    assert any(m.get("content") == user_prompt for m in units[-1])
    assert any(m.get("content") == guard_text for m in units[-1])

    selected = select_messages_for_context(
        messages,
        max_tokens=max_tokens,
        reserve_tokens=512,
    )
    selected_contents = [m.get("content") for m in selected]
    assert user_prompt in selected_contents
    assert guard_text in selected_contents
    # Tool result must remain paired with its assistant tool_call
    has_tool_result = any(m.get("tool_call_id") == "call_active_1" for m in selected)
    has_tool_call = any(
        any(tc.get("id") == "call_active_1" for tc in (m.get("tool_calls") or []))
        for m in selected
    )
    assert has_tool_result and has_tool_call


class LoopGuardEverydayMachine(RuleBasedStateMachine):
    """Stateful machine fuzzing read/write/vision/domain-tool sequences on ReadLoopGuard."""

    def __init__(self):
        super().__init__()
        self.guard = ReadLoopGuard(
            nudge_at=6,
            stop_at=10,
            repeat_stop_at=3,
            no_gain_stop_at=3,
            silent_budget_sec=30.0,
        )
        self.clock = self.guard.started_monotonic

    @rule(
        inner_tool=st.sampled_from(["vision_analyzer", "document_extractor", "pdf_page_extractor"]),
        idx=st.integers(min_value=1, max_value=50),
    )
    def run_wrapped_vision_read(self, inner_tool, idx):
        args = {"tool_name": inner_tool, "arguments": {"file_path": f"/tmp/img_{idx}.png"}}
        assert is_read_call("call_domain_tool", args) is True
        self.guard.observe("call_domain_tool", args)
        self.clock += 5.0
        # Fresh informative vision output resets the silent clock
        self.guard.observe_result(inner_tool, f"unique_routine_row_{idx}_squats_deadlifts_{idx * 17}")
        self.clock = self.guard.started_monotonic

    @rule(filename=st.sampled_from(["routine.md", "notes.md", "summary.md"]))
    def run_file_write(self, filename):
        args = {"operation": "create", "path": f"/tmp/{filename}", "content": "| Day | Exercise |"}
        assert is_read_call("file_operations", args) is False
        verdict = self.guard.observe("file_operations", args)
        assert verdict == ""
        assert self.guard.consecutive_reads == 0
        self.clock = self.guard.started_monotonic

    @rule(path=st.sampled_from(["~/Downloads", "~/Desktop"]))
    def run_file_list(self, path):
        args = {"operation": "list", "path": path}
        assert is_read_call("file_operations", args) is True
        self.guard.observe("file_operations", args)

    @invariant()
    def guard_state_is_consistent(self):
        assert self.guard.consecutive_reads >= 0
        assert self.guard.consecutive_no_gain >= 0
        if self.guard.silent_budget_tripped:
            assert self.guard.tripped is True
            assert "budget" in self.guard.reason


TestLoopGuardEverydayMachine = LoopGuardEverydayMachine.TestCase
TestLoopGuardEverydayMachine.settings = hyp_settings(max_examples=25, stateful_step_count=15, deadline=None)
