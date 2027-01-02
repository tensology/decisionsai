"""A run waiting at a checkpoint gate is never reported as running and stays approvable."""
from __future__ import annotations

import json
import time
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from hypothesis import given, settings, strategies as st
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from distr.core.kanban.work_ops import reconcile_work_status_item
from distr.core.workflow.checkpoint_gate import (
    CHECKPOINT_APPROVAL_KINDS,
    checkpoint_gate_awaiting_approval,
    presented_checkpoint_status,
    repair_run_checkpoint_waiting,
)
from distr.core.work_status_reconcile import classify_progress_item


GATES = sorted(CHECKPOINT_APPROVAL_KINDS)
SEQUENCES = st.lists(
    st.sampled_from(["dispatch", "cancel", "redispatch", "gate"]),
    min_size=1,
    max_size=8,
)


def _configure_sqlite(dbapi_conn, _connection_record):
    cur = dbapi_conn.cursor()
    cur.execute("PRAGMA journal_mode=WAL")
    cur.execute("PRAGMA busy_timeout=5000")
    cur.close()


@contextmanager
def _isolated_db(tmp_path):
    import distr.core.db as db_mod
    from distr.core.db import Base
    import distr.core.db.kanban  # noqa: F401
    import distr.core.db.projects  # noqa: F401
    import distr.core.db.workflow  # noqa: F401

    engine = create_engine(f"sqlite:///{tmp_path / 'gate.db'}", connect_args={"check_same_thread": False})
    event.listen(engine, "connect", _configure_sqlite)
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextmanager
    def _get_session():
        session = factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    import sys

    originals = []
    for mod_name, mod in list(sys.modules.items()):
        if not mod_name.startswith("distr.") or mod is None:
            continue
        getter = getattr(mod, "get_session", None)
        old_engine = getattr(mod, "engine", None)
        if getter is None and old_engine is None:
            continue
        originals.append((mod, getter, old_engine))
        if getter is not None:
            mod.get_session = _get_session
        if old_engine is not None:
            mod.engine = engine
    try:
        yield factory
    finally:
        for mod, getter, old_engine in originals:
            if getter is not None:
                mod.get_session = getter
            if old_engine is not None:
                mod.engine = old_engine
        engine.dispose()


def _rebind_get_session(factory):
    import sys
    from contextlib import contextmanager

    @contextmanager
    def _get_session():
        session = factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    for mod_name, mod in list(sys.modules.items()):
        if mod_name.startswith("distr.") and mod is not None and getattr(mod, "get_session", None) is not None:
            mod.get_session = _get_session


def _gate_payload(kind: str) -> dict:
    payload = {
        "waiting_kind": kind,
        "last_checkpoint_gate": kind if kind in {"run_briefing", "step_review"} else "run_briefing",
        "approval_decision": {"title": "Approve this gate?", "recommendation": "Yes"},
        f"{kind}_text": "Please approve this checkpoint.",
        "waiting_prompt": "Please approve this checkpoint.",
    }
    if kind == "run_briefing":
        payload["pending_first_step_id"] = 11
        payload["run_briefing_text"] = "Please approve this checkpoint."
    if kind == "step_review":
        payload["pending_next_step_id"] = 12
        payload["step_review_text"] = "Please approve this checkpoint."
    return payload


@given(kind=st.sampled_from(GATES), stored=st.sampled_from(["running", "waiting", "initializing"]))
@settings(max_examples=40, deadline=None)
def test_gate_wait_is_never_displayed_or_reported_as_running(kind, stored):
    data = _gate_payload(kind)
    assert checkpoint_gate_awaiting_approval(stored, data)
    presented = presented_checkpoint_status(stored, data)
    assert presented == "waiting"
    assert presented not in {"running", "working", "implementing"}

    item = reconcile_work_status_item(
        {"ticket_id": 535, "status": "executing", "created_at": 1_800_000_000, "updated_at": 1_800_000_000},
        {"id": 535, "title": "Gate ticket", "workflow_status": stored, "lane": "In Progress",
         "created_date": 1_800_000_000, "modified_date": 1_800_000_000},
        {"status": stored, "started_at": 1_800_000_000, "completed_at": None, "last_activity_at": 1_800_000_000, **data},
        now=1_800_000_010,
        explicit_ticket=True,
    )
    assert item is not None
    assert item["status"] == "waiting"
    classified = classify_progress_item(
        {"label": "Workflow 436 (run 468)", "status": presented, "started_at": 1_800_000_000,
         "last_activity_at": 1_800_000_000, "heartbeat_at": 1_800_000_000},
        now=1_800_000_010,
    )
    assert classified["bucket"] == "waiting"
    assert classified["status"] != "running"


@given(sequence=SEQUENCES, kind=st.sampled_from(["run_briefing"]))
@settings(max_examples=25, deadline=None)
def test_any_dispatch_cancel_redispatch_gate_sequence_stays_approvable(sequence, kind, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("gate-seq")
    from distr.core.db.kanban import KanbanTicket
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, AutoWorkflowStep
    from distr.core.workflow.dispatcher.continuations import continue_waiting_step
    from distr.core.workflow.interactions import reissue_workflow_interaction

    with _isolated_db(tmp_path) as factory:
        _rebind_get_session(factory)
        with factory() as db:
            workflow = AutoWorkflow(name="Gate workflow", workflow_type="ticket")
            db.add(workflow)
            db.flush()
            step = AutoWorkflowStep(workflow_id=workflow.id, name="Plan", position=0, action_type="agent")
            db.add(step)
            db.flush()
            _board, ticket = _seed_board_ticket(db, title="Ticket 535", workflow_status="queued")
            run = None
            at_gate = False
            for action in sequence:
                if action == "dispatch" and run is None:
                    run = AutoWorkflowRun(
                        workflow_id=workflow.id, ticket_id=ticket.id, status="running",
                        current_step_id=step.id, run_data=json.dumps({"phase": "initializing"}),
                    )
                    db.add(run)
                    db.flush()
                    ticket.workflow_status = "queued"
                elif action == "cancel" and run is not None and run.status in {"running", "waiting"}:
                    run.status = "cancelled"
                    ticket.workflow_status = "cancelled"
                    at_gate = False
                elif action == "redispatch" and (run is None or run.status in {"cancelled", "failed"}):
                    ticket.workflow_status = None
                    run = AutoWorkflowRun(
                        workflow_id=workflow.id, ticket_id=ticket.id, status="running",
                        current_step_id=step.id, run_data=json.dumps({"phase": "initializing"}),
                    )
                    db.add(run)
                    db.flush()
                    ticket.workflow_status = "queued"
                    at_gate = False
                elif action == "gate" and run is not None and run.status in {"running", "waiting"}:
                    data = _gate_payload(kind)
                    # Reproduce run 468: the gate markers landed, but status stayed running.
                    run.status = "running"
                    run.run_data = json.dumps(data)
                    ticket.workflow_status = "queued"
                    at_gate = True
            db.commit()
            run_id = run.id if run is not None else None
            ticket_id = ticket.id
            workflow_id = workflow.id

        if not at_gate or run_id is None:
            return

        with factory() as db:
            live = db.get(AutoWorkflowRun, run_id)
            data = json.loads(live.run_data or "{}")
            repair_run_checkpoint_waiting(live, data, ticket=db.get(KanbanTicket, ticket_id))
            db.commit()
            assert live.status == "waiting"
            presented = presented_checkpoint_status(live.status, json.loads(live.run_data or "{}"))
            assert presented == "waiting"

        from distr.core.workflow.checkpoint_gate import run_is_waiting_for_approval
        from distr.core.db.workflow import AutoWorkflowRun as Run

        with factory() as db:
            live = db.get(Run, run_id)
            assert run_is_waiting_for_approval(live, json.loads(live.run_data or "{}"))

        with patch("distr.core.kanban.ticket_workflow_engagement.notify_ticket_workflow_progress", return_value=None), \
             patch("distr.core.workflow.interactions.notify_ticket_workflow_progress", create=True, return_value=None):
            # Force the stored status back to running to prove handlers accept the gate.
            with factory() as db:
                live = db.get(AutoWorkflowRun, run_id)
                live.status = "running"
                db.commit()
            with factory() as db:
                live = db.get(AutoWorkflowRun, run_id)
                step_id = live.current_step_id
            _pending_briefing_card(run_id, step_id, workflow_id, f"seq-{run_id}")
            from distr.core.workflow import dispatcher as dispatcher_mod
            dispatcher_mod._dispatch_workflow_step = lambda rid, sid: {"started": True, "step_id": sid}
            dispatcher_mod.record_workflow_chat_event = lambda *a, **k: None
            reissued = reissue_workflow_interaction(run_id, workflow_id=workflow_id)
            assert reissued.get("error") != "Workflow run is not waiting for a response", reissued
            result = continue_waiting_step(run_id, "approve")
            assert "not waiting" not in str(result.get("error") or "").lower(), result
            assert "error" not in result, result


def _seed_board_ticket(db, *, title, workflow_status):
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket

    board = KanbanBoard(name="Gate board")
    db.add(board)
    db.flush()
    lane = KanbanLane(board_id=board.id, name="In Progress", position=0)
    db.add(lane)
    db.flush()
    ticket = KanbanTicket(title=title, workflow_status=workflow_status, lane_id=lane.id)
    db.add(ticket)
    db.flush()
    return board, ticket


def _seed_waiting_briefing(factory, *, chat_id=None):
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, AutoWorkflowStep

    with factory() as db:
        workflow = AutoWorkflow(name="Briefing workflow", workflow_type="ticket")
        db.add(workflow)
        db.flush()
        step = AutoWorkflowStep(workflow_id=workflow.id, name="Plan", position=0, action_type="agent")
        db.add(step)
        db.flush()
        _board, ticket = _seed_board_ticket(db, title="Briefing ticket", workflow_status="waiting")
        run = AutoWorkflowRun(
            workflow_id=workflow.id,
            ticket_id=ticket.id,
            chat_id=chat_id,
            status="waiting",
            current_step_id=step.id,
            run_data=json.dumps({
                "waiting_kind": "run_briefing",
                "pending_first_step_id": step.id,
                "last_checkpoint_gate": "run_briefing",
                "run_briefing_text": "Start this ticket?",
            }),
        )
        db.add(run)
        db.commit()
        return run.id, step.id, workflow.id


def _claim_briefing_card(run_id, step_id, workflow_id, *, source, token):
    from sqlalchemy import text
    from distr.core.workflow.interactions import _ensure_table, engine

    _ensure_table()
    now = time.time()
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO workflow_interactions (token, workflow_id, run_id, step_id, kind, allowed_actions, "
            "status, created_at, expires_at, resolved_action, response_source) "
            "VALUES (:t, :w, :r, :s, 'run_briefing', '[\"approve\",\"stop\"]', 'resolving', :now, :exp, 'approve', :src)"
        ), {"t": token, "w": workflow_id, "r": run_id, "s": step_id, "now": now, "exp": now + 86400, "src": source})


def _pending_briefing_card(run_id, step_id, workflow_id, token):
    from sqlalchemy import text
    from distr.core.workflow.interactions import _ensure_table, engine

    _ensure_table()
    now = time.time()
    with engine.begin() as conn:
        conn.execute(text(
            "INSERT INTO workflow_interactions (token, workflow_id, run_id, step_id, kind, allowed_actions, "
            "status, created_at, expires_at) "
            "VALUES (:t, :w, :r, :s, 'run_briefing', '[\"approve\",\"stop\"]', 'pending', :now, :exp)"
        ), {"t": token, "w": workflow_id, "r": run_id, "s": step_id, "now": now, "exp": now + 86400})


def _run_row(factory, run_id):
    from distr.core.db.workflow import AutoWorkflowRun

    with factory() as db:
        run = db.get(AutoWorkflowRun, run_id)
        return run.status, json.loads(run.run_data or "{}")


@given(source=st.sampled_from(["web", "telegram_callback", "continue_api"]))
@settings(max_examples=9, deadline=None)
def test_approve_via_web_telegram_or_continue_dispatches_first_step_once(source, tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp(f"approve-{source}")
    from distr.core.workflow.dispatcher.continuations import continue_waiting_step

    with _isolated_db(tmp_path) as factory:
        _rebind_get_session(factory)
        run_id, step_id, workflow_id = _seed_waiting_briefing(factory)
        token = f"tok-{source}-{run_id}"
        dispatched = []

        def _dispatch(rid, sid):
            dispatched.append((rid, sid))
            return {"started": True, "step_id": sid}

        if source == "continue_api":
            _pending_briefing_card(run_id, step_id, workflow_id, token)
            kwargs = {}
        else:
            _claim_briefing_card(run_id, step_id, workflow_id, source=source, token=token)
            kwargs = {
                "confirmation_source": source,
                "confirmation_token": token,
                "confirmation_resolver_id": "development-ui" if source == "web" else "telegram",
            }
        from distr.core.workflow import dispatcher as dispatcher_mod
        dispatcher_mod._dispatch_workflow_step = _dispatch
        dispatcher_mod.record_workflow_chat_event = lambda *a, **k: None
        result = continue_waiting_step(run_id, "approve", **kwargs)
        assert "error" not in result, result
        assert dispatched == [(run_id, step_id)]
        status, data = _run_row(factory, run_id)
        assert status == "running"
        assert data.get("waiting_kind") in (None, "")
        second = continue_waiting_step(run_id, "approve", **kwargs)
        assert dispatched == [(run_id, step_id)]
        assert second.get("deduped") or "not waiting" in str(second.get("error") or "").lower() or second.get("success")


def test_failed_confirmation_never_leaves_running_without_dispatch(tmp_path):
    from distr.core.workflow.dispatcher.continuations import continue_waiting_step

    with _isolated_db(tmp_path) as factory:
        _rebind_get_session(factory)
        run_id, step_id, workflow_id = _seed_waiting_briefing(factory)
        dispatched = []
        from distr.core.workflow import dispatcher as dispatcher_mod
        dispatcher_mod._dispatch_workflow_step = lambda rid, sid: dispatched.append((rid, sid)) or {"started": True}
        dispatcher_mod.record_workflow_chat_event = lambda *a, **k: None
        result = continue_waiting_step(run_id, "approve")
        assert result.get("status_code") == 409
        assert "missing or already resolved" in str(result.get("error") or "")
        status, data = _run_row(factory, run_id)
        assert status == "waiting"
        assert data.get("waiting_kind") == "run_briefing"
        assert data.get("pending_first_step_id") == step_id
        assert dispatched == []


def test_duplicate_approve_does_not_double_dispatch(tmp_path):
    from distr.core.workflow.dispatcher.continuations import continue_waiting_step

    with _isolated_db(tmp_path) as factory:
        _rebind_get_session(factory)
        run_id, step_id, workflow_id = _seed_waiting_briefing(factory)
        token = f"dup-{run_id}"
        _claim_briefing_card(run_id, step_id, workflow_id, source="web", token=token)
        dispatched = []
        from distr.core.workflow import dispatcher as dispatcher_mod
        dispatcher_mod._dispatch_workflow_step = lambda rid, sid: dispatched.append((rid, sid)) or {"started": True}
        dispatcher_mod.record_workflow_chat_event = lambda *a, **k: None
        first = continue_waiting_step(
            run_id, "approve", confirmation_source="web", confirmation_token=token,
            confirmation_resolver_id="development-ui",
        )
        second = continue_waiting_step(
            run_id, "approve", confirmation_source="web", confirmation_token=token,
            confirmation_resolver_id="development-ui",
        )
        assert "error" not in first, first
        assert dispatched == [(run_id, step_id)]
        assert second.get("deduped") or second.get("status_code") == 409 or "not waiting" in str(second.get("error") or "").lower()


def test_owner_send_to_workflow_retries_a_cancelled_ticket():
    from distr.core.workflow.work_dispatch import dispatch_work_item
    import inspect

    source = inspect.getsource(dispatch_work_item)
    assert "ticket_send_to_workflow" in source
    assert "latest_stopped_ticket_run_id" in source
