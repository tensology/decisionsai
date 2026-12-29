"""Property & stateful tests for conversation context integrity and ReadLoopGuard.

Proves that:
1. Synthetic [LOOP GUARD] / [SILENT WORK BUDGET] notes never split the active user turn
   in select_messages_for_context, so the user's real request and tool outputs are
   never evicted during synthesis (exact regression for chat 2565 turns 6705-6706).
2. Tool call / tool result pairs remain intact in selected context.
3. Forward-progress writes and vision/document reads reset the silent-work clock while
   runaway identical read loops, no-gain read loops, and silent-budget overruns
   deterministically terminate.
"""
from __future__ import annotations

from hypothesis import example, given, settings as hyp_settings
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


@hyp_settings(max_examples=40, deadline=None)
@given(
    repeat_stop_at=st.integers(min_value=2, max_value=7),
    filename=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=1, max_size=20),
    wrapped=st.booleans(),
)
@example(repeat_stop_at=3, filename="notes", wrapped=False)
def test_property_runaway_identical_reads_always_terminate(repeat_stop_at, filename, wrapped):
    """Repeating the exact same read call repeat_stop_at times must always trip ReadLoopGuard."""
    guard = ReadLoopGuard(
        nudge_at=20,
        stop_at=30,
        repeat_stop_at=repeat_stop_at,
        no_gain_stop_at=20,
        silent_budget_sec=300.0,
    )
    if wrapped:
        tool_name = "call_domain_tool"
        args = {"tool_name": "file_operations", "arguments": {"operation": "read", "path": f"/tmp/{filename}.md"}}
    else:
        tool_name = "file_operations"
        args = {"operation": "read", "path": f"/tmp/{filename}.md"}

    verdicts = [guard.observe(tool_name, args) for _ in range(repeat_stop_at)]
    assert verdicts[-1] == "stop", f"Expected stop on repeat #{repeat_stop_at}, got {verdicts}"
    assert guard.tripped is True
    assert guard.reason


class LoopGuardEverydayMachine(RuleBasedStateMachine):
    """Stateful machine fuzzing read/write/vision/runaway-read/no-gain/budget sequences on ReadLoopGuard."""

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

    @rule(filename=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=1, max_size=16))
    def run_file_write(self, filename):
        args = {"operation": "create", "path": f"/tmp/{filename}.md", "content": "| Day | Exercise |"}
        assert is_read_call("file_operations", args) is False
        verdict = self.guard.observe("file_operations", args)
        assert verdict == ""
        assert self.guard.consecutive_reads == 0
        self.clock = self.guard.started_monotonic

    @rule(path=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-/", min_size=1, max_size=24))
    def run_file_list(self, path):
        args = {"operation": "list", "path": f"/tmp/{path}"}
        assert is_read_call("file_operations", args) is True
        self.guard.observe("file_operations", args)

    @rule(target_name=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=1, max_size=16))
    def run_runaway_identical_read_burst(self, target_name):
        """Generate a runaway identical read burst and prove the guard terminates it."""
        args = {"operation": "read", "path": f"/tmp/runaway_{target_name}.txt"}
        verdict = ""
        for _ in range(self.guard.repeat_stop_at):
            verdict = self.guard.observe("file_operations", args)
            if verdict == "stop":
                break
        assert verdict == "stop", "Runaway identical reads failed to trigger stop"
        assert self.guard.tripped is True
        assert self.guard.reason

    @rule(tool_name=st.sampled_from(["file_operations", "vision_analyzer", "document_extractor"]))
    def run_no_gain_burst(self, tool_name):
        """Consecutive empty/error results must trip the information-gain entropy guard."""
        verdict = ""
        for _ in range(self.guard.no_gain_stop_at):
            verdict = self.guard.observe_result(tool_name, "", is_error=True)
            if verdict == "stop":
                break
        assert verdict == "stop", "Consecutive no-gain tool results failed to trip guard"
        assert self.guard.tripped is True

    @rule(extra_sec=st.floats(min_value=0.1, max_value=30.0, allow_nan=False, allow_infinity=False))
    def overrun_silent_budget(self, extra_sec):
        """Exceeding silent_budget_sec after at least one read must trip silent_budget."""
        if self.guard.total_reads < 1 or self.guard.silent_budget_tripped:
            return
        self.clock = self.guard.started_monotonic + self.guard.silent_budget_sec + extra_sec
        verdict = self.guard.check_silent_budget(now_monotonic=self.clock)
        assert verdict == "silent_budget"
        assert self.guard.silent_budget_tripped is True
        assert self.guard.tripped is True
        assert "budget" in self.guard.reason

    @invariant()
    def guard_state_is_consistent(self):
        assert self.guard.consecutive_reads >= 0
        assert self.guard.consecutive_no_gain >= 0
        if self.guard.silent_budget_tripped:
            assert self.guard.tripped is True
            assert bool(self.guard.reason)
        if self.guard.tripped:
            assert bool(self.guard.reason)


TestLoopGuardEverydayMachine = LoopGuardEverydayMachine.TestCase
TestLoopGuardEverydayMachine.settings = hyp_settings(max_examples=25, stateful_step_count=15, deadline=None)
