"""Timer bookkeeping preserves request freshness without hiding actual edits."""

from datetime import datetime
from types import SimpleNamespace

import pytest

from tests.core.test_orchestrator_proactive import _factory, _session_ctx, _seed_work_signal


@pytest.mark.parametrize("edit_request", [False, True])
def test_timer_only_update_preserves_freshness_but_request_edit_revises_it(tmp_path, edit_request):
    from distr.core.db.kanban import KanbanTicket
    from distr.core.reports.ticket_calendar import MIN_BLOCK_SECONDS
    from distr.core.workflow.development_control import _sync_ticket_time

    factory = _factory(tmp_path)
    ids = _seed_work_signal(factory, tmp_path)
    original = datetime(2026, 1, 1)
    with _session_ctx(factory) as db:
        db.get(KanbanTicket, ids.ticket_id).modified_date = original
    with _session_ctx(factory) as db:
        ticket = db.get(KanbanTicket, ids.ticket_id)
        if edit_request:
            ticket.description = "A genuinely revised request."
        _sync_ticket_time(db, SimpleNamespace(local_ticket_id=ids.ticket_id), MIN_BLOCK_SECONDS)
    with _session_ctx(factory) as db:
        ticket = db.get(KanbanTicket, ids.ticket_id)
        assert ticket.time_spent
        assert (ticket.modified_date != original) is edit_request
