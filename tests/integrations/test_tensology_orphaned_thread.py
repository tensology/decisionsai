from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest

from distr.core import tensology_client as tc
from distr.core.incoming import telegram_updates


@pytest.fixture
def state_sync(monkeypatch):
    with tc._TENSOLOGY_TICKETS_LOCK:
        monkeypatch.setattr(tc, "_TENSOLOGY_TICKETS", {})
        monkeypatch.setattr(tc, "_ORPHANED_TENSOLOGY_THREADS", {})
    monkeypatch.setattr(tc, "_LAST_STATE_SYNC", 0.0)
    monkeypatch.setattr(tc, "_ticket_push_paused", lambda: False)
    monkeypatch.setattr(telegram_updates, "sync_local_proposal_outcomes", lambda: None)
    monkeypatch.setattr(telegram_updates, "flush_execution_updates", lambda: None)
    client = MagicMock()
    monkeypatch.setattr(tc, "configured_tensology_client", lambda **kwargs: client)
    monkeypatch.setattr(tc, "_existing_tensology_thread", lambda ticket: int(ticket["decisions_thread_id"]))
    sync = MagicMock()
    monkeypatch.setattr(tc, "_sync_tensology_ticket_state", sync)
    return client, sync


@pytest.fixture
def orphan():
    return {"id": 81, "reference": "TEST-81", "decisions_thread_id": "42", "execution_status": "development"}


def test_missing_thread_warns_once_across_three_ticks(state_sync, orphan, caplog):
    client, sync = state_sync
    sync.side_effect = LookupError("Development thread not found.")
    tc._remember_tensology_tickets([orphan])

    for _ in range(3):
        assert tc.sync_tensology_execution_states(force=True) == 0

    sync.assert_called_once_with(client, orphan, 42)
    assert [(record.levelname, record.getMessage()) for record in caplog.records if record.name == tc.__name__] == [
        ("WARNING", "Tensology ticket TEST-81 points at missing Development thread 42; "
                    "skipping its state sync until the ticket is re-linked."),
    ]
    client.patch.assert_not_called()


def test_healthy_claimed_ticket_after_orphan_still_syncs(state_sync, orphan):
    client, sync = state_sync
    healthy = {**orphan, "id": 82, "reference": "TEST-82", "decisions_thread_id": "43"}
    sync.side_effect = [LookupError("Development thread not found."), True]
    tc._remember_tensology_tickets([orphan, healthy])

    assert tc.sync_tensology_execution_states(force=True) == 1
    assert sync.call_args_list == [call(client, orphan, 42), call(client, healthy, 43)]


def test_relinked_ticket_resumes_sync_and_clears_orphan(state_sync, orphan):
    client, sync = state_sync
    relinked = {**orphan, "decisions_thread_id": "43"}
    sync.side_effect = [LookupError("Development thread not found."), False]
    tc._remember_tensology_tickets([orphan])
    assert tc.sync_tensology_execution_states(force=True) == 0

    tc._remember_tensology_tickets([relinked])
    assert tc.sync_tensology_execution_states(force=True) == 0

    assert sync.call_args_list == [call(client, orphan, 42), call(client, relinked, 43)]
    with tc._TENSOLOGY_TICKETS_LOCK:
        assert orphan["id"] not in tc._ORPHANED_TENSOLOGY_THREADS


def test_ticket_claimed_on_a_reply_turn_resolves_to_its_thread(monkeypatch):
    """A ticket pointing at a reply turn (child chat) must route follow-ups to the root thread."""
    import distr.core.db as db_module
    import distr.core.kanban.proposal_tickets as pt

    chats = {1509: SimpleNamespace(parent_id=None), 1561: SimpleNamespace(parent_id=1509)}

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def get(self, _model, key):
            return chats.get(key)

    monkeypatch.setattr(db_module, "get_session", lambda: Session())
    monkeypatch.setattr(pt, "find_thread_for_tensology_ticket", lambda ticket: None)
    assert tc._existing_tensology_thread({"id": 1179, "decisions_thread_id": "1561"}) == 1509
    assert tc._existing_tensology_thread({"id": 1179, "decisions_thread_id": "1509"}) == 1509
    monkeypatch.setattr(pt, "find_thread_for_tensology_ticket", lambda ticket: 1561)
    assert tc._existing_tensology_thread({"id": 1179}) == 1509


@pytest.fixture
def cross_project_claim(monkeypatch):
    import distr.core.db as db_module
    import distr.core.kanban.proposal_tickets as proposal_tickets

    chats = {
        42: SimpleNamespace(parent_id=None, project_id=10),
        43: SimpleNamespace(parent_id=42, project_id=10),
    }
    session = MagicMock()
    session.__enter__.return_value.get.side_effect = lambda model, key: chats.get(key)
    monkeypatch.setattr(db_module, "get_session", lambda: session)
    monkeypatch.setattr(proposal_tickets, "find_thread_for_tensology_ticket", lambda ticket: None)
    return {
        "id": 81,
        "reference": "TEST-81",
        "decisions_thread_id": "43",
        "decisions_project_id": 2,
        "execution_status": "development",
    }


def test_reply_claim_in_another_project_never_reaches_media_handling(monkeypatch, cross_project_claim):
    client = MagicMock()
    localize = MagicMock(side_effect=AssertionError("cannot handle media for another project"))
    monkeypatch.setattr(tc, "_resolve_tensology_project", lambda ticket: {"id": 2})
    monkeypatch.setattr(tc, "_localize_tensology_attachments", localize)

    assert tc._process_tensology_ticket(client, cross_project_claim) is False

    localize.assert_not_called()
    client.patch.assert_not_called()
    client.post.assert_not_called()


def test_state_sync_never_uses_root_claim_in_another_project(state_sync, cross_project_claim):
    client, sync = state_sync
    tc._remember_tensology_tickets([{**cross_project_claim, "decisions_thread_id": "42"}])

    assert tc.sync_tensology_execution_states(force=True) == 0

    sync.assert_not_called()
    client.patch.assert_not_called()


def test_catch_up_preserves_a_claim_whose_thread_is_missing(monkeypatch, cross_project_claim):
    client = MagicMock()
    localize = MagicMock(side_effect=AssertionError("cannot handle media for a missing thread"))
    create = MagicMock()
    monkeypatch.setattr(tc, "_resolve_tensology_project", lambda ticket: {"id": 2})
    monkeypatch.setattr(tc, "_localize_tensology_attachments", localize)
    monkeypatch.setattr(tc, "_create_tensology_thread", create)
    ticket = {**cross_project_claim, "decisions_thread_id": "44", "execution_status": "blocked"}

    assert tc._process_tensology_ticket(client, ticket) is False

    localize.assert_not_called()
    create.assert_not_called()
    client.patch.assert_not_called()
    client.post.assert_not_called()


@pytest.mark.parametrize('dead_id', [42, '42'])
def test_release_dead_thread_uses_official_execution_route(monkeypatch, dead_id):
    client = tc.TensologyClient('https://unused.invalid', 'test-only')
    request = MagicMock(return_value={'decisions_thread_id': ''})
    monkeypatch.setattr(tc.TensologyClient, '_request', request)
    assert client.release_dead_ticket_thread(81, dead_id) == {'decisions_thread_id': ''}
    request.assert_called_once_with(
        'PATCH', 'tickets/81/execution',
        body={'thread_id': '', 'replace_dead_thread_id': '42'},
        idempotency_key='tensology-ticket-81-release-dead-42', approved=False,
    )


@pytest.mark.parametrize('dead_id', [None, 42])
def test_claim_thread_only_claims_without_starting_run(monkeypatch, dead_id):
    client = tc.TensologyClient('https://unused.invalid', 'test-only')
    request = MagicMock(return_value={'decisions_thread_id': '43'})
    monkeypatch.setattr(tc.TensologyClient, '_request', request)
    assert client.claim_ticket_thread(81, 43, decisions_project_id=8,
                                    replace_dead_thread_id=dead_id) == {'decisions_thread_id': '43'}
    body = {'thread_id': '43', 'decisions_project_id': '8', 'status': 'queued'}
    if dead_id is not None:
        body['replace_dead_thread_id'] = '42'
    request.assert_called_once_with(
        'POST', 'tickets/81/execution', body=body,
        idempotency_key=f'tensology-ticket-81-claim-43-from-{dead_id or "unclaimed"}', approved=False,
    )


@pytest.mark.parametrize('value', ['', None, '   ', 'x' * 121])
def test_execution_helpers_reject_missing_thread_ids_without_requests(monkeypatch, value):
    client = tc.TensologyClient('https://unused.invalid', 'test-only')
    request = MagicMock()
    monkeypatch.setattr(tc.TensologyClient, '_request', request)
    with pytest.raises(ValueError):
        client.release_dead_ticket_thread(81, value)
    with pytest.raises(ValueError):
        client.claim_ticket_thread(81, value, decisions_project_id=8)
    with pytest.raises(ValueError):
        client.claim_ticket_thread(81, 43, decisions_project_id=8, replace_dead_thread_id=value or '')
    request.assert_not_called()


def test_claim_cannot_replace_itself(monkeypatch):
    client = tc.TensologyClient('https://unused.invalid', 'test-only')
    request = MagicMock()
    monkeypatch.setattr(tc.TensologyClient, '_request', request)
    with pytest.raises(ValueError):
        client.claim_ticket_thread(81, 43, decisions_project_id=8, replace_dead_thread_id=43)
    request.assert_not_called()
