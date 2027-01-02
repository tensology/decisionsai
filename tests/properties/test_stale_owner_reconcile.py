"""Hypothesis properties for Development running badges and stale-owner reconcile.

The Development spinner reads chats.params.development.execution. Chat 580 was
left as {status: running, backend_id: pi, turn_id: 7138, started_at: 2026-12-30}
after an app quit, with no live owner.
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime, timedelta

from hypothesis import HealthCheck, given, settings as hyp_settings
from hypothesis import strategies as st

from distr.core.stale_owner_reconcile import (
    finalize_development_execution,
    reconcile_stale_owners,
    view_thread_execution,
)
from distr.core.work_status_reconcile import present_thread_execution

_HYP = dict(
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)

CHAT_580_EXECUTION = {
    "status": "running",
    "backend_id": "pi",
    "turn_id": 7138,
    "started_at": "2026-12-30T07:00:06",
}

_OPEN = ("running", "queued", "starting", "initializing", "busy", "in_progress")


def _budget(pre_push: int, nightly: int) -> int:
    profile = (
        os.environ.get("DECISIONS_PROPERTY_PROFILE")
        or os.environ.get("CLAIM_EFFECT_PROFILE")
        or ""
    ).strip().lower()
    return nightly if profile in {"nightly", "slow"} else pre_push


def test_chat_580_stuck_running_execution_is_not_shown_running():
    """Exact live shape: pi turn left running after quit, days later, no owner."""
    now = datetime(2027, 1, 2, 16, 0, 0).timestamp()
    shown = view_thread_execution(580, CHAT_580_EXECUTION, now=now)
    assert shown["status"] != "running"
    assert shown["status"] == "interrupted"
    assert shown.get("age")
    presented = present_thread_execution(CHAT_580_EXECUTION, {"started_at": CHAT_580_EXECUTION["started_at"]}, now=now)
    assert presented["status"] == "interrupted"


def test_chat_580_restart_reconcile_finalizes_execution_and_is_idempotent():
    from distr.core.db import Chat, get_session

    params = {
        "development": {
            "source_type": "automation",
            "source_ref": "auto_16",
            "execution": dict(CHAT_580_EXECUTION),
        }
    }
    with get_session() as db:
        chat = Chat(
            title="Load latest RelightSA DB",
            params=json.dumps(params),
            modified_date=datetime(2026, 12, 31, 12, 0, 0),
        )
        db.add(chat)
        db.commit()
        chat_id = int(chat.id)

    first = reconcile_stale_owners(reason="startup", now=datetime(2027, 1, 2, 16, 0, 0))
    assert first["executed"] is False
    with get_session() as db:
        stored = json.loads(db.get(Chat, chat_id).params)
    execution = stored["development"]["execution"]
    assert execution["status"] not in _OPEN
    assert execution["status"] == "interrupted"
    assert execution.get("interrupt_reason") == "startup"

    second = reconcile_stale_owners(reason="startup", now=datetime(2027, 1, 2, 16, 0, 0))
    assert second["threads"] == 0
    with get_session() as db:
        again = json.loads(db.get(Chat, chat_id).params)["development"]["execution"]
    assert again["status"] == "interrupted"
    assert again.get("completed_at") == execution.get("completed_at")


def test_turn_exit_finalizes_open_development_execution():
    from distr.core.db import Chat, get_session

    with get_session() as db:
        chat = Chat(title="mid-flight", params=json.dumps({"development": {"execution": dict(CHAT_580_EXECUTION)}}))
        db.add(chat)
        db.commit()
        chat_id = int(chat.id)
    assert finalize_development_execution(chat_id, reason="turn_exit") is True
    with get_session() as db:
        status = json.loads(db.get(Chat, chat_id).params)["development"]["execution"]["status"]
    assert status == "interrupted"
    assert finalize_development_execution(chat_id, reason="turn_exit") is False


@hyp_settings(max_examples=_budget(16, 40), **_HYP)
@given(
    status=st.sampled_from(_OPEN + ("completed", "cancelled", "failed", "interrupted")),
    started_days_ago=st.integers(min_value=0, max_value=40),
    live_pid=st.booleans(),
    active_turn=st.booleans(),
)
def test_view_never_shows_running_without_a_live_owner(status, started_days_ago, live_pid, active_turn):
    now = time.time()
    started = datetime.utcfromtimestamp(now - started_days_ago * 86400).isoformat()
    execution = {"status": status, "backend_id": "pi", "turn_id": 7138, "started_at": started}
    owner = {
        "pid": os.getpid() if live_pid else 999_999_999,
        "active_turn": active_turn,
        "started_at": started,
    }
    shown = present_thread_execution(execution, owner, now=now)
    recent = started_days_ago == 0
    live = live_pid or active_turn or recent
    if status in _OPEN and not live:
        assert shown["status"] != "running"
        assert shown["status"] == "interrupted"
        assert shown.get("age")
    if status in _OPEN and live:
        assert shown["status"] == status


@hyp_settings(max_examples=_budget(8, 20), **_HYP)
@given(
    status=st.sampled_from(_OPEN),
    started_days_ago=st.integers(min_value=2, max_value=30),
)
def test_reconciler_finalizes_stale_execution_and_never_executes(status, started_days_ago, monkeypatch):
    from distr.core.db import Chat, get_session

    calls = {"dispatch": 0}

    def _boom(*_args, **_kwargs):
        calls["dispatch"] += 1
        raise AssertionError("reconciler must not dispatch work")

    monkeypatch.setattr("distr.core.stale_owner_reconcile._active_turn", lambda _chat_id: False)
    started = (datetime.utcnow() - timedelta(days=started_days_ago)).replace(microsecond=0).isoformat()
    with get_session() as db:
        chat = Chat(
            title="generated stale",
            params=json.dumps({"development": {"execution": {"status": status, "backend_id": "pi", "started_at": started}}}),
        )
        db.add(chat)
        db.commit()
        chat_id = int(chat.id)

    result = reconcile_stale_owners(reason="periodic")
    assert result["executed"] is False
    assert calls["dispatch"] == 0
    with get_session() as db:
        stored = json.loads(db.get(Chat, chat_id).params)["development"]["execution"]["status"]
    assert stored not in _OPEN

    again = reconcile_stale_owners(reason="periodic")
    assert again["executed"] is False
    with get_session() as db:
        stored_again = json.loads(db.get(Chat, chat_id).params)["development"]["execution"]["status"]
    assert stored_again == stored


def test_reconciler_leaves_a_live_owner_running(monkeypatch):
    from distr.core.db import Chat, get_session

    with get_session() as db:
        chat = Chat(
            title="live turn",
            params=json.dumps({
                "development": {
                    "execution": {
                        "status": "running",
                        "backend_id": "pi",
                        "started_at": datetime.utcnow().isoformat(),
                    }
                }
            }),
        )
        db.add(chat)
        db.commit()
        live_id = int(chat.id)
    monkeypatch.setattr("distr.core.stale_owner_reconcile._active_turn", lambda chat_id: int(chat_id) == live_id)

    reconcile_stale_owners(reason="periodic")
    with get_session() as db:
        status = json.loads(db.get(Chat, live_id).params)["development"]["execution"]["status"]
    assert status == "running"
