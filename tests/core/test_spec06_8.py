from unittest.mock import Mock
from distr.core import tensology_project_sync as sync
from distr.core import tensology_client as tickets
from distr.core.incoming import telegram_updates


def test_conflict_set_logs_only_on_change(monkeypatch, caplog):
    monkeypatch.setattr(sync, "_last_conflicts", frozenset())
    monkeypatch.setattr(sync, "collect_projects", lambda: [])
    client = Mock()
    response = {"scope": "all", "new_projects_non_billable": True, "conflicts": [{"decisions_project_id": 701, "reason": "Review"}]}
    client.post.return_value = response
    monkeypatch.setattr(sync, "configured_tensology_client", lambda **kw: client)
    sync.sync_projects(force=True)
    sync.sync_projects(force=True)
    assert len([r for r in caplog.records if "needs review" in r.message]) == 1
    response["conflicts"] = [{"decisions_project_id": 702, "reason": "Review"}]
    sync.sync_projects(force=True)
    assert len([r for r in caplog.records if "needs review" in r.message]) == 2


def test_missing_thread_warns_once_over_three_passes(monkeypatch, caplog):
    monkeypatch.setattr(tickets, "_TENSOLOGY_TICKETS", {701: {"id": 701, "decisions_thread_id": "702"}})
    monkeypatch.setattr(tickets, "_ORPHANED_TENSOLOGY_THREADS", {})
    monkeypatch.setattr(tickets, "_ticket_push_paused", lambda: False)
    monkeypatch.setattr(tickets, "_existing_tensology_thread", lambda ticket: 702)
    monkeypatch.setattr(tickets, "configured_tensology_client", lambda **kw: Mock())
    monkeypatch.setattr(tickets, "_sync_tensology_ticket_state", Mock(side_effect=LookupError))
    monkeypatch.setattr(telegram_updates, "flush_execution_updates", lambda: None)
    monkeypatch.setattr(telegram_updates, "sync_local_proposal_outcomes", lambda: None)
    for _ in range(3):
        tickets.sync_tensology_execution_states(force=True)
    assert len([r for r in caplog.records if "missing Development thread" in r.message]) == 1
