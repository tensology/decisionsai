"""Regression tests for Telegram/voice retry of failed and cancelled tickets."""

from __future__ import annotations

from types import SimpleNamespace

from distr.core.agent.services.llm.tool_execution_policy import _is_unsuccessful_tool_result
from distr.core.work_intake.service import closed_ticket_execution_error


def test_closed_ticket_error_allows_explicit_retry_of_failed_and_cancelled():
    lane = SimpleNamespace(name="In Progress")
    board = SimpleNamespace(archived=False)

    for st in ("failed", "cancelled", "canceled"):
        t = SimpleNamespace(workflow_status=st)
        # Without retry flag: still refuses
        err = closed_ticket_execution_error(t, lane, board, retrying_closed_run=False)
        assert err and "Review its result before retrying" in err
        # With explicit owner retry: allowed
        assert closed_ticket_execution_error(t, lane, board, retrying_closed_run=True) is None


def test_refused_send_to_cli_is_classified_as_unsuccessful():
    msg = (
        "That ticket needs its original request confirmed before it can start. "
        "REFERENCE: The previous execution is marked failed. Review its result before retrying."
    )
    assert _is_unsuccessful_tool_result("create_ticket", msg) is True
