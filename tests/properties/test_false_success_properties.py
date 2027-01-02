"""Property tests for the false-success defense.

Fuzzes tool results, batch counts, calendar aliases, clipboard lengths, and
claim/receipt pairs. Kept small enough for the pre-push property run.
"""

from __future__ import annotations

from hypothesis import given, settings as hyp_settings
from hypothesis import strategies as st

from distr.core.agent.claim_receipt_guard import evaluate_claim_against_receipts
from distr.core.agent.clipboard_intake import CLIPBOARD_INLINE_LIMIT, format_clipboard_block
from distr.core.agent.tool_outcome import classify_tool_outcome, classify_tool_result_status
from distr.core.agent.tools.integrations.google_workspace_tool import (
    _CALENDAR_ACTION_ALIASES,
    normalize_google_workspace_action_name,
)
from distr.core.agent.user_parameter_memory import extract_user_parameters

_HYP = dict(max_examples=40, deadline=None, database=None)

_ERROR_PREFIXES = st.sampled_from(
    [
        "Error: ",
        "Error building deterministic capability: ",
        "Error executing tool: ",
        "Failed: ",
        "Unknown action ",
        "Could not ",
        "Unable to ",
    ]
)


@hyp_settings(**_HYP)
@given(prefix=_ERROR_PREFIXES, detail=st.text(min_size=0, max_size=40))
def test_error_shaped_results_never_classify_as_completed(prefix: str, detail: str) -> None:
    result = prefix + detail.replace("\n", " ")
    assert classify_tool_result_status(result) in {"failed", "timed_out"}


@hyp_settings(**_HYP)
@given(
    created=st.integers(min_value=0, max_value=50),
    requested=st.integers(min_value=1, max_value=50),
)
def test_batch_status_matches_created_vs_requested(created: int, requested: int) -> None:
    created = min(created, requested)
    failed = requested - created
    result = f"Batch calendar: created {created} event(s), failed {failed}, input rows {requested}."
    status = classify_tool_result_status(result)
    if created < requested:
        assert status == "partial"
    else:
        assert status == "completed"


@hyp_settings(**_HYP)
@given(alias=st.sampled_from(sorted(_CALENDAR_ACTION_ALIASES)))
def test_calendar_aliases_normalize_to_known_actions(alias: str) -> None:
    canonical = normalize_google_workspace_action_name(alias)
    assert canonical == _CALENDAR_ACTION_ALIASES[alias]
    assert canonical != alias or alias == canonical


@hyp_settings(**_HYP)
@given(alias=st.sampled_from(sorted(_CALENDAR_ACTION_ALIASES)))
def test_calendar_alias_lookup_is_case_insensitive(alias: str) -> None:
    mixed = alias.swapcase()
    assert normalize_google_workspace_action_name(mixed) == _CALENDAR_ACTION_ALIASES[alias]


@hyp_settings(**_HYP)
@given(length=st.integers(min_value=1, max_value=CLIPBOARD_INLINE_LIMIT + 2500))
def test_clipboard_block_never_drops_payload_silently(length: int, tmp_path_factory) -> None:
    payload = ("protocol-" + ("z" * 20) + "\n") * max(1, length // 30)
    payload = payload[:length]
    folder = tmp_path_factory.mktemp("clip")
    block = format_clipboard_block(payload, persist_dir=str(folder))
    if len(payload.strip()) <= CLIPBOARD_INLINE_LIMIT:
        assert payload.strip() in block
    else:
        files = list(folder.glob("clipboard-*.txt"))
        assert files, "large clipboard must be persisted"
        assert files[0].read_text(encoding="utf-8") == payload.strip()
        assert str(files[0]) in block


@hyp_settings(**_HYP)
@given(
    day=st.integers(min_value=1, max_value=28),
    month=st.sampled_from(
        [
            "January",
            "February",
            "March",
            "April",
            "May",
            "June",
            "July",
            "August",
            "September",
            "October",
            "November",
            "December",
        ]
    ),
)
def test_day_month_phrases_extract_iso_start_date(day: int, month: str) -> None:
    from datetime import date

    params = extract_user_parameters(
        f"Start on the {day}th of {month}",
        today=date(2027, 1, 1),
    )
    assert params["start_date"].endswith(f"-{day:02d}")
    assert len(params["start_date"]) == 10


@hyp_settings(**_HYP)
@given(
    created=st.integers(min_value=0, max_value=20),
    requested=st.integers(min_value=1, max_value=20),
)
def test_created_all_claim_rewritten_when_receipt_is_short(created: int, requested: int) -> None:
    created = min(created, requested)
    result = f"Batch calendar: created {created} event(s), failed {requested - created}, input rows {requested}."
    outcome = classify_tool_outcome(result, tool_name="google_workspace")
    claim = f"Done. Created all {requested} events."
    rewritten, reason = evaluate_claim_against_receipts(claim, [outcome])
    if created < requested:
        assert reason
        assert rewritten != claim
        assert str(created) in rewritten
    else:
        assert reason == ""
        assert rewritten == claim
