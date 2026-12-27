"""Property-based and stateful invariants for ticket close-out gates and CLI progress limits.

Eliminates class-of-bug regressions like ticket #518 where incoming channel
tickets (mailshot/gmail/whatsapp/telegram/slack/incoming_proposal) were
blocked by G1 canonical packet checks after finishing and passing tests, while
preserving fail-closed security for board tickets, explicit implementation
contracts, failed/cancelled runs (T2), and missing typed evidence.
"""
from __future__ import annotations

import json
import tempfile
from types import SimpleNamespace

import pytest
from hypothesis import given, settings as hyp_settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, rule

from distr.core.kanban import state_guard, validation
from distr.core.project_cli_backends.progress_watch import ProgressWatch


def test_invariant_protected_lane_sets_stay_in_sync():
    """Cross-module SSOT invariant: T2 state_guard and G1 validation must agree
    on every protected QA/Complete lane name so no lane alias can bypass T2."""
    assert state_guard.PROTECTED_FORWARD_LANES == (validation._QA_NAMES | validation._COMPLETE_NAMES)


_INCOMING_PROVIDERS = sorted(validation._INCOMING_CHANNEL_PROVIDERS)
_BOARD_PROVIDERS = [None, "", "board", "manual", "development", "jira", "trello"]
_GATED_LANES = sorted(validation._QA_NAMES | validation._COMPLETE_NAMES)
_NON_GATED_LANES = ["Backlog", "To Do", "In Progress", "Blocked", "Triage"]
_NON_COMPLETED_RUN_STATUSES = [
    "failed",
    "cancelled",
    "blocked",
    "running",
    "round_limit",
    "timeout",
    "stale",
    "unverified",
]

_IMPL_TITLES = st.sampled_from([
    "Fix authentication code email timestamps",
    "Implement CSV export for invoices",
    "Client issue from Ellouise Meadway: Incorrect Timestamps",
    "Refactor webhook retry worker",
    "Update database migration for users",
])

_SOURCE_TURN_IDS = st.one_of(
    st.just("email-ac44f37c3c6998f5640c21a5"),
    st.just("whatsapp-msg-99123"),
    st.just("ui:/telegram/proposal/approve:42"),
    st.just("slack-1735000000.000100"),
    st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789-_:/", min_size=1, max_size=40),
)


def _make_ticket(*, as_dict: bool, **fields):
    return dict(fields) if as_dict else SimpleNamespace(**fields)


@hyp_settings(max_examples=80, deadline=None)
@given(
    provider=st.sampled_from(_INCOMING_PROVIDERS),
    lane=st.sampled_from(_GATED_LANES),
    title=_IMPL_TITLES,
    source_turn_id=_SOURCE_TURN_IDS,
    as_dict=st.booleans(),
)
def test_property_incoming_channel_tickets_without_canonical_contract_pass_g1(
    provider, lane, title, source_turn_id, as_dict,
):
    """Any incoming channel ticket without explicit canonical contract flags
    must not be falsely blocked by G1 when T2 and closure_gate pass."""
    with tempfile.TemporaryDirectory() as tmpdir, pytest.MonkeyPatch.context() as mp:
        mp.setenv("DECISIONS_EVIDENCE_DIR", tmpdir)
        mp.setattr("distr.core.workspace_memory.state.closure_gate", lambda *_a, **_kw: {"ok": True, "missing": []})
        ticket = _make_ticket(
            as_dict=as_dict,
            title=title,
            description=f"Run this through the workflow: {title}",
            source_provider=provider,
            context_notes=json.dumps({
                "source_request": {
                    "source_request_quote": f"Run this through the workflow: {title}",
                    "source_turn_id": source_turn_id,
                },
            }),
        )
        validation.require_validation_lane(518, lane, ticket=ticket)


@hyp_settings(max_examples=60, deadline=None)
@given(
    provider=st.sampled_from(_INCOMING_PROVIDERS),
    lane=st.sampled_from(_GATED_LANES),
    flag=st.sampled_from(["defect", "code_change"]),
    as_dict=st.booleans(),
)
def test_property_explicit_canonical_contract_never_bypasses_g1_even_for_incoming_channels(
    provider, lane, flag, as_dict,
):
    """Fail-closed invariant: if an incoming ticket explicitly declares a
    canonical implementation contract (defect/code_change), G1 MUST enforce
    a canonical evidence packet."""
    with tempfile.TemporaryDirectory() as tmpdir, pytest.MonkeyPatch.context() as mp:
        mp.setenv("DECISIONS_EVIDENCE_DIR", tmpdir)
        mp.setattr("distr.core.workspace_memory.state.closure_gate", lambda *_a, **_kw: {"ok": True, "missing": []})
        ticket = _make_ticket(
            as_dict=as_dict,
            title="Fix critical bug",
            source_provider=provider,
            context_notes=json.dumps({
                "contract": {flag: True},
                "source_request": {"source_turn_id": "email-123"},
            }),
        )
        with pytest.raises(validation.ValidationBlocked, match="canonical evidence packet"):
            validation.require_validation_lane(518, lane, ticket=ticket)


@hyp_settings(max_examples=60, deadline=None)
@given(
    provider=st.sampled_from(_INCOMING_PROVIDERS),
    lane=st.sampled_from(_GATED_LANES),
    bad_status=st.sampled_from(_NON_COMPLETED_RUN_STATUSES),
    read_only_violated=st.booleans(),
    as_dict=st.booleans(),
)
def test_property_t2_state_guard_always_blocks_failed_or_violated_incoming_tickets(
    provider, lane, bad_status, read_only_violated, as_dict,
):
    """Fail-closed invariant: T2 atomic state guard runs BEFORE any channel
    exemption and must reject non-completed runs or read-only violations."""
    with tempfile.TemporaryDirectory() as tmpdir, pytest.MonkeyPatch.context() as mp:
        mp.setenv("DECISIONS_EVIDENCE_DIR", tmpdir)
        ticket = _make_ticket(
            as_dict=as_dict,
            title="Client issue from Ellouise",
            source_provider=provider,
            last_run_status=bad_status,
            read_only_violated=read_only_violated,
            context_notes=json.dumps({"source_request": {"source_turn_id": "email-123"}}),
        )
        with pytest.raises(validation.ValidationBlocked):
            validation.require_validation_lane(518, lane, ticket=ticket)


@hyp_settings(max_examples=40, deadline=None)
@given(
    provider=st.sampled_from(_INCOMING_PROVIDERS),
    lane=st.sampled_from(_GATED_LANES),
    missing_claim=st.text(alphabet="abcdefghijklmnopqrstuvwxyz_ ", min_size=3, max_size=24),
)
def test_property_typed_evidence_gate_always_blocks_incoming_tickets_with_missing_evidence(
    provider, lane, missing_claim,
):
    """Fail-closed invariant: closure_gate runs BEFORE any channel exemption."""
    with tempfile.TemporaryDirectory() as tmpdir, pytest.MonkeyPatch.context() as mp:
        mp.setenv("DECISIONS_EVIDENCE_DIR", tmpdir)
        mp.setattr(
            "distr.core.workspace_memory.state.closure_gate",
            lambda *_a, **_kw: {"ok": False, "missing": [{"claim": missing_claim.strip() or "tests_passed"}]},
        )
        ticket = SimpleNamespace(
            title="Client issue",
            source_provider=provider,
            context_notes=json.dumps({"source_request": {"source_turn_id": "email-123"}}),
        )
        with pytest.raises(validation.ValidationBlocked, match="Typed evidence gate"):
            validation.require_validation_lane(518, lane, ticket=ticket)


@hyp_settings(max_examples=60, deadline=None)
@given(
    provider=st.sampled_from(_BOARD_PROVIDERS),
    lane=st.sampled_from(_GATED_LANES),
    title=_IMPL_TITLES,
    as_dict=st.booleans(),
)
def test_property_board_tickets_without_canonical_packet_always_fail_closed(
    provider, lane, title, as_dict,
):
    """Fail-closed invariant: standard board/manual/development tickets without
    a canonical evidence packet must continue to raise G1."""
    with tempfile.TemporaryDirectory() as tmpdir, pytest.MonkeyPatch.context() as mp:
        mp.setenv("DECISIONS_EVIDENCE_DIR", tmpdir)
        mp.setattr("distr.core.workspace_memory.state.closure_gate", lambda *_a, **_kw: {"ok": True, "missing": []})
        ticket = _make_ticket(
            as_dict=as_dict,
            title=title,
            description="",
            source_provider=provider,
            context_notes="{}",
        )
        with pytest.raises(validation.ValidationBlocked, match="canonical evidence packet"):
            validation.require_validation_lane(518, lane, ticket=ticket)


@hyp_settings(max_examples=60, deadline=None)
@given(
    raw_notes=st.one_of(
        st.none(),
        st.just(""),
        st.just("{invalid json"),
        st.just("[]"),
        st.just("123"),
        st.just('{"contract": null, "requested_execution_policy": [], "source_request": "bad"}'),
    ),
    lane=st.sampled_from(_GATED_LANES),
)
def test_property_malformed_context_notes_never_crash_and_fail_closed_for_board_tickets(
    raw_notes, lane,
):
    """Resilience invariant: malformed context_notes never raise TypeError/AttributeError
    and fail closed with ValidationBlocked for non-incoming tickets."""
    with tempfile.TemporaryDirectory() as tmpdir, pytest.MonkeyPatch.context() as mp:
        mp.setenv("DECISIONS_EVIDENCE_DIR", tmpdir)
        mp.setattr("distr.core.workspace_memory.state.closure_gate", lambda *_a, **_kw: {"ok": True, "missing": []})
        ticket = SimpleNamespace(title="Implement feature", context_notes=raw_notes, source_provider=None)
        with pytest.raises(validation.ValidationBlocked, match="canonical evidence packet"):
            validation.require_validation_lane(518, lane, ticket=ticket)


@hyp_settings(max_examples=40, deadline=None)
@given(
    lane=st.sampled_from(_NON_GATED_LANES),
    provider=st.sampled_from(_BOARD_PROVIDERS + _INCOMING_PROVIDERS),
)
def test_property_non_gated_lanes_never_block(lane, provider):
    """Non-QA/Complete lanes must never trigger G1."""
    with tempfile.TemporaryDirectory() as tmpdir, pytest.MonkeyPatch.context() as mp:
        mp.setenv("DECISIONS_EVIDENCE_DIR", tmpdir)
        ticket = SimpleNamespace(title="Implement feature", source_provider=provider, context_notes="{}")
        validation.require_validation_lane(518, lane, ticket=ticket)


@hyp_settings(max_examples=80, deadline=None)
@given(
    max_rounds=st.integers(min_value=1, max_value=25),
    turns=st.lists(st.integers(min_value=1, max_value=6), min_size=1, max_size=30),
)
def test_property_progress_watch_counts_parallel_tools_per_turn_as_one_round(max_rounds, turns):
    """ProgressWatch round accounting invariant:
    - Multiple parallel tool calls inside one Pi turn_start..turn_end bracket
      count as exactly 1 round.
    - round_limit triggers if and only if total tool-bearing turns > max_rounds.
    """
    limits = SimpleNamespace(tool_rounds=max_rounds, stale_seconds=300, hard_seconds=1800, sources={})
    watch = ProgressWatch(limits, started_at=0.0, snapshot={})
    now = 1.0
    call_seq = 0

    for tool_count in turns:
        watch.observe({"type": "turn_start"}, now)
        for _ in range(tool_count):
            call_seq += 1
            cid = f"call-{call_seq}"
            watch.observe(
                {"type": "tool_execution_start", "toolName": "bash", "toolCallId": cid, "args": {"command": f"echo {call_seq}"}},
                now,
            )
            watch.observe(
                {"type": "tool_execution_end", "toolName": "bash", "toolCallId": cid, "isError": False},
                now + 0.05,
            )
        watch.observe({"type": "turn_end"}, now + 0.1)
        now += 0.2

    report = watch.stop(now)
    if len(turns) > max_rounds:
        assert report is not None
        assert report["outcome"] == "INCOMPLETE"
        assert report["run_status"] == "round_limit"
        assert report["round_count"] == {"used": max_rounds, "max": max_rounds}
    else:
        assert report is None
        assert watch.rounds == len(turns)


class TicketCloseoutStateMachine(RuleBasedStateMachine):
    """Stateful model checking arbitrary retry/evidence/lane transitions."""

    def __init__(self):
        super().__init__()
        self._tmpdir = tempfile.TemporaryDirectory()
        self._mp = pytest.MonkeyPatch()
        self._mp.setenv("DECISIONS_EVIDENCE_DIR", self._tmpdir.name)
        self.provider = "mailshot"
        self.has_contract_impl = False
        self.last_run_status = "completed"
        self.read_only_violated = False
        self.closure_ok = True

    def teardown(self):
        self._mp.undo()
        self._tmpdir.cleanup()

    @rule(provider=st.sampled_from(_INCOMING_PROVIDERS + _BOARD_PROVIDERS))
    def set_origin(self, provider):
        self.provider = provider

    @rule(flag=st.booleans())
    def set_contract_impl(self, flag):
        self.has_contract_impl = flag

    @rule(status=st.sampled_from(["completed", *_NON_COMPLETED_RUN_STATUSES]))
    def record_run_outcome(self, status):
        self.last_run_status = status

    @rule(violated=st.booleans())
    def set_read_only_violation(self, violated):
        self.read_only_violated = violated

    @rule(ok=st.booleans())
    def set_typed_evidence(self, ok):
        self.closure_ok = ok

    @rule(lane=st.sampled_from(_GATED_LANES + _NON_GATED_LANES))
    def attempt_lane_transition(self, lane):
        self._mp.setattr(
            "distr.core.workspace_memory.state.closure_gate",
            lambda *_a, **_kw: {"ok": self.closure_ok, "missing": [] if self.closure_ok else [{"claim": "tests"}]},
        )
        notes = {"source_request": {"source_turn_id": "email-518"}}
        if self.has_contract_impl:
            notes["contract"] = {"code_change": True}
        ticket = SimpleNamespace(
            title="Fix authentication email timestamps",
            source_provider=self.provider,
            last_run_status=self.last_run_status,
            read_only_violated=self.read_only_violated,
            context_notes=json.dumps(notes),
        )
        is_gated_lane = lane.strip().lower() in (validation._QA_NAMES | validation._COMPLETE_NAMES)
        is_incoming = (str(self.provider or "").strip().lower() in validation._INCOMING_CHANNEL_PROVIDERS)
        should_allow = (
            not is_gated_lane
            or (
                self.last_run_status == "completed"
                and not self.read_only_violated
                and self.closure_ok
                and is_incoming
                and not self.has_contract_impl
            )
        )
        if should_allow:
            validation.require_validation_lane(518, lane, ticket=ticket)
        else:
            with pytest.raises(validation.ValidationBlocked):
                validation.require_validation_lane(518, lane, ticket=ticket)


TestTicketCloseoutStateMachine = TicketCloseoutStateMachine.TestCase
TestTicketCloseoutStateMachine.settings = hyp_settings(max_examples=40, stateful_step_count=15, deadline=None)
