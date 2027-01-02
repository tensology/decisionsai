"""Hypothesis machine for the Development claim-versus-effect lifecycle.

Drives real plan, ticket, workflow, thread, subagent, delegation, swarm, lane,
review, gate, handover, and completion paths against a recording fake world.
Chaos rules kill backends, quit and restart, drop notifications, time out
subagents, duplicate events, cancel from the UI, and advance the clock.
"""
from __future__ import annotations

from hypothesis import settings as hyp_settings
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule
from hypothesis import strategies as st

from tests._support.claim_effect.dev_driver import DevelopmentLifecycleEnv, development_examples, development_steps
from tests._support.claim_effect.dev_invariants import check_development_invariants


class DevelopmentClaimEffectMachine(RuleBasedStateMachine):
    """Stateful Development lifecycle with chaos injection."""

    def __init__(self) -> None:
        super().__init__()
        self.env = DevelopmentLifecycleEnv()
        self.planned = False
        self.started = False

    def teardown(self) -> None:
        self.env.close()

    @rule()
    def plan_tickets(self) -> None:
        self.env.plan_and_ticket()
        self.planned = True

    @precondition(lambda self: self.planned)
    @rule()
    def start_workflow(self) -> None:
        self.env.start_workflow()
        self.started = True

    @precondition(lambda self: self.planned)
    @rule(mode=st.sampled_from(["success", "failure", "partial", "crash", "hang"]))
    def thread_turn(self, mode: str) -> None:
        self.env.thread_turn(mode)

    @precondition(lambda self: self.planned)
    @rule()
    def spawn_subagent(self) -> None:
        self.env.spawn_child(hang=False)

    @precondition(lambda self: self.planned)
    @rule()
    def delegate_work(self) -> None:
        self.env.delegate()

    @precondition(lambda self: self.planned)
    @rule(fail_child=st.booleans())
    def swarm_wave(self, fail_child: bool) -> None:
        self.env.run_swarm(fail_child=fail_child)

    @precondition(lambda self: self.planned)
    @rule()
    def lanes_and_chunks(self) -> None:
        self.env.run_lanes()

    @precondition(lambda self: self.started)
    @rule(fail_review=st.booleans())
    def review_gate(self, fail_review: bool) -> None:
        self.env.review_and_gate(fail_review=fail_review)

    @precondition(lambda self: self.planned)
    @rule()
    def handover_gate(self) -> None:
        self.env.handover(accept=True)

    @precondition(lambda self: self.started)
    @rule()
    def complete_parent(self) -> None:
        self.env.complete()

    @rule()
    def chaos_kill_backend(self) -> None:
        if not self.planned:
            self.env.plan_and_ticket()
            self.planned = True
        self.env.kill_backend()

    @rule()
    def chaos_quit_restart(self) -> None:
        if not self.planned:
            self.env.plan_and_ticket()
            self.planned = True
        if self.started:
            self.env.start_workflow()
        self.env.quit_and_restart()

    @rule()
    def chaos_crash_restart(self) -> None:
        if not self.planned:
            self.env.plan_and_ticket()
            self.planned = True
        if self.started:
            self.env.thread_turn("hang")
        self.env.crash_and_restart()

    @rule()
    def chaos_drop_notification(self) -> None:
        self.env.drop_notification()

    @precondition(lambda self: self.planned)
    @rule()
    def chaos_timeout_subagent(self) -> None:
        self.env.timeout_subagent()

    @precondition(lambda self: self.planned)
    @rule()
    def chaos_duplicate_event(self) -> None:
        self.env.duplicate_event()

    @precondition(lambda self: self.planned)
    @rule()
    def chaos_cancel_ui(self) -> None:
        self.env.cancel_from_ui()

    @rule()
    def chaos_advance_clock(self) -> None:
        self.env.advance_clock()

    @invariant()
    def claims_match_effects(self) -> None:
        check_development_invariants(self.env)


DevelopmentClaimEffectMachine.TestCase.settings = hyp_settings(
    max_examples=development_examples(3, 12),
    stateful_step_count=development_steps(8, 18),
    deadline=None,
)
TestDevelopmentClaimEffectMachine = DevelopmentClaimEffectMachine.TestCase
