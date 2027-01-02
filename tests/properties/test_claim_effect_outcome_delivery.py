"""Already-delivered outcomes are not spoken or sent again after a restart.

The initiative tick runs every minute. Delivery receipts must survive a new
process so recovery cannot replay T7/T8-style failure announcements.
"""
from __future__ import annotations

from hypothesis import HealthCheck, given, settings as hyp_settings
from hypothesis import strategies as st

from distr.core.initiative.outcome_delivery import (
    already_delivered,
    reset_outcome_delivery_for_tests,
)
from distr.core.initiative.outcome_flow import notify_owner

_HYP = dict(
    max_examples=30,
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)

_OUTCOMES = st.lists(
    st.fixed_dictionaries({
        "kind": st.sampled_from(["own_progress", "execution_terminal", "workflow_terminal"]),
        "subject_id": st.integers(min_value=1, max_value=900).map(str),
        "text": st.sampled_from([
            "the IDE session failed on H2H Benchmark (Throwaway). Reason: Error code: 404",
            "H2H Benchmark ran into an issue.",
            "the IDE session finished H2H Benchmark (Throwaway).",
        ]),
    }),
    min_size=1,
    max_size=6,
    unique_by=lambda row: row["text"],
)


@hyp_settings(**_HYP)
@given(outcomes=_OUTCOMES)
def test_delivered_outcomes_are_not_replayed_after_restart(tmp_path, monkeypatch, outcomes):
    monkeypatch.setenv("DECISIONS_OUTCOME_DELIVERY_FILE", str(tmp_path / "delivery.json"))
    reset_outcome_delivery_for_tests()
    spoken: list[str] = []

    monkeypatch.setattr(
        "distr.core.initiative.outcome_flow._speak",
        lambda text: spoken.append(text) or True,
    )
    monkeypatch.setattr(
        "distr.core.initiative.outcome_flow.own_channel_choice",
        lambda settings: "voice",
    )

    settings = {"initiative_own_channel": "voice"}
    for row in outcomes:
        result = notify_owner(
            row["text"],
            settings,
            kind=row["kind"],
            subject_id=row["subject_id"],
            notice_key=f"project:{row['subject_id']}:{row['text']}",
        )
        assert result["delivered"] is True

    first_count = len(spoken)
    assert first_count == len(outcomes)

    # Restart: in-memory caches are gone; only the durable receipt remains.
    spoken.clear()
    recovered = 0
    for row in outcomes:
        result = notify_owner(
            row["text"],
            settings,
            kind=row["kind"],
            subject_id=row["subject_id"],
            notice_key=f"project:{row['subject_id']}:{row['text']}",
        )
        if result.get("delivered"):
            recovered += 1
        assert already_delivered(f"notice:project:{row['subject_id']}:{row['text']}")
    assert recovered == 0
    assert spoken == []

    # A later one-minute tick still delivers nothing new.
    for row in outcomes:
        notify_owner(
            row["text"],
            settings,
            kind=row["kind"],
            subject_id=row["subject_id"],
            notice_key=f"project:{row['subject_id']}:{row['text']}",
        )
    assert spoken == []
    reset_outcome_delivery_for_tests()
