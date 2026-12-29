"""Pillar 2 (Machines E & F): Crash recovery, corrupted packet resilience, and response integrity."""
from __future__ import annotations

import json
from contextlib import contextmanager
from types import SimpleNamespace

from hypothesis import given, settings as hyp_settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, rule

from distr.core.work_kernel.checkpoints import (
    build_incomplete_checkpoint,
    format_checkpoint_resume_prompt,
    load_latest_thread_checkpoint,
)


class _FakeQuery:
    def __init__(self, row):
        self._row = row

    def filter(self, *_args, **_kwargs):
        return self

    def order_by(self, *_args, **_kwargs):
        return self

    def first(self):
        return self._row


class _FakeDB:
    def __init__(self, row, *, crash: bool = False):
        self._row = row
        self._crash = crash

    def query(self, *_args, **_kwargs):
        if self._crash:
            raise RuntimeError("simulated sqlite lock / crash")
        return _FakeQuery(self._row)


_RAW_PACKET_STRATEGY = st.one_of(
    st.none(),
    st.just(""),
    st.text(alphabet="{}[]:,\"' abcdef0123456789", min_size=1, max_size=40),
    st.builds(
        lambda val: json.dumps({"status": "failed", "handoff_checkpoint": val}),
        st.one_of(st.text(max_size=20), st.integers(), st.lists(st.integers(), max_size=3), st.none()),
    ),
    st.builds(
        lambda attempts, reason: json.dumps({
            "status": "failed",
            "handoff_checkpoint": {"attempt_count": attempts, "reason": reason},
        }),
        st.integers(min_value=1, max_value=10),
        st.sampled_from(["round_limit", "stale", "blocked", "failed", "waiting_on_billing"]),
    ),
)


class CrashRecoveryStateMachine(RuleBasedStateMachine):
    """Machine E: fuzzes arbitrary corrupted output_packet JSON, DB lock crashes, and
    status transitions to prove checkpoint loading never crashes and always
    converges to a safe state (None on completed/corrupt/crash, dict on valid)."""

    def __init__(self):
        super().__init__()
        self.row = None
        self.db_crash = False
        self.expect_valid_checkpoint = False

    @rule(
        status=st.sampled_from(["failed", "blocked", "round_limit", "stale", "completed"]),
        raw_packet=_RAW_PACKET_STRATEGY,
    )
    def set_session_row(self, status, raw_packet):
        self.row = SimpleNamespace(id=1, ticket_id=518, status=status, output_packet=raw_packet)
        self.db_crash = False
        parsed = None
        if isinstance(raw_packet, str) and raw_packet.strip():
            try:
                parsed = json.loads(raw_packet)
            except ValueError:
                parsed = None
        self.expect_valid_checkpoint = (
            status != "completed"
            and isinstance(parsed, dict)
            and isinstance(parsed.get("handoff_checkpoint"), dict)
        )

    @rule()
    def inject_db_crash(self):
        self.db_crash = True
        self.expect_valid_checkpoint = False

    @rule()
    def verify_load_converges_cleanly(self):
        @contextmanager
        def _provider():
            yield _FakeDB(self.row, crash=self.db_crash)

        loaded = load_latest_thread_checkpoint(ticket_id=518, session_provider=_provider)
        if self.expect_valid_checkpoint:
            assert isinstance(loaded, dict)
            prompt = format_checkpoint_resume_prompt(loaded)
            assert "[PRIOR ATTEMPT CHECKPOINT" in prompt
        else:
            assert loaded is None


TestCrashRecoveryStateMachine = CrashRecoveryStateMachine.TestCase
TestCrashRecoveryStateMachine.settings = hyp_settings(max_examples=50, stateful_step_count=12, deadline=None)


@hyp_settings(max_examples=80, deadline=None)
@given(
    status=st.sampled_from(["failed", "blocked", "round_limit", "stale", "waiting_on_billing"]),
    raw_error=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789 :._-/", min_size=1, max_size=120),
    unverified_claim=st.text(alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 %.!", min_size=5, max_size=80),
)
def test_machine_f_checkpoint_preserves_failure_reason_without_false_completion_status(
    status, raw_error, unverified_claim,
):
    """Machine F: an incomplete checkpoint MUST retain a non-empty non-completed
    status and concrete directive even when the worker text claimed 100% done."""
    cp = build_incomplete_checkpoint(
        status=status,
        error=raw_error,
        output_text=unverified_claim,
    )
    assert cp["status"] != "completed"
    assert cp["reason"] != "completed"
    assert cp["next_step_hint"]
    resume = format_checkpoint_resume_prompt(cp)
    assert "Previous attempts: 1" in resume
    assert "Directive:" in resume
