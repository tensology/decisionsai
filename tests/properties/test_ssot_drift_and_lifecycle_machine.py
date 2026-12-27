"""Pillar 1 & 2 (Machine A): Cross-module SSOT drift gates and ghost-card invariants."""
from __future__ import annotations

from hypothesis import given, settings as hyp_settings
from hypothesis import strategies as st

from distr.core.kanban import state_guard, validation
from distr.core.work_intake.contracts import WorkIntakeSource
from distr.core.work_kernel import policy


def test_ssot_protected_lanes_have_zero_drift():
    assert state_guard.PROTECTED_FORWARD_LANES == policy.PROTECTED_FORWARD_LANES
    assert (validation._QA_NAMES | validation._COMPLETE_NAMES) == policy.PROTECTED_FORWARD_LANES


def test_ssot_non_complete_run_statuses_have_zero_drift():
    assert state_guard.NON_COMPLETE_RUN_STATUSES == policy.NON_COMPLETE_RUN_STATUSES


def test_ssot_incoming_channel_sources_are_covered():
    external_channels = {
        WorkIntakeSource.TELEGRAM.value,
        WorkIntakeSource.WHATSAPP.value,
        WorkIntakeSource.GMAIL.value,
        WorkIntakeSource.MAILSHOT.value,
        WorkIntakeSource.SLACK.value,
    }
    assert external_channels.issubset(policy.INCOMING_CHANNEL_PROVIDERS)
    assert validation._INCOMING_CHANNEL_PROVIDERS == policy.INCOMING_CHANNEL_PROVIDERS


@hyp_settings(max_examples=80, deadline=None)
@given(
    lane=st.sampled_from(sorted(policy.PROTECTED_FORWARD_LANES)),
    status=st.sampled_from(sorted(policy.NON_COMPLETE_RUN_STATUSES)),
    ticket_id=st.integers(min_value=1, max_value=100_000),
)
def test_property_ghost_card_audit_catches_every_protected_lane_alias(lane, status, ticket_id):
    """Any ticket in ANY protected lane alias without status=='completed' must be flagged."""
    ghosts = state_guard.audit_board_ghost_cards([
        {"id": ticket_id, "title": "Test card", "lane": lane, "last_run_status": status},
    ])
    assert len(ghosts) == 1
    assert ghosts[0]["ticket_id"] == ticket_id
    assert ghosts[0]["recommended_lane"] == "In Progress"


@hyp_settings(max_examples=40, deadline=None)
@given(
    lane=st.sampled_from(sorted(policy.PROTECTED_FORWARD_LANES)),
    ticket_id=st.integers(min_value=1, max_value=100_000),
)
def test_property_completed_cards_are_never_flagged_as_ghosts(lane, ticket_id):
    ghosts = state_guard.audit_board_ghost_cards([
        {"id": ticket_id, "title": "Verified card", "lane": lane, "last_run_status": "completed"},
    ])
    assert ghosts == []
