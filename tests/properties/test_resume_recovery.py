"""Eligibility properties and restart regressions for universal resume."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

from hypothesis import HealthCheck, given, settings as hyp_settings
from hypothesis import strategies as st

from distr.core.resume_ledger import claim_side_effect, complete_side_effect
from distr.core.resume_recovery import (
    checkpoint_open_work_for_quit,
    recover_and_resume_on_startup,
    resume_eligibility,
    side_effect_decision,
    thread_resume_prompt,
)
from distr.core.stale_owner_reconcile import finalize_open_executions_on_exit
from distr.core.workflow.run_prompts import DEFAULT_MAX_AUTO_RESUMES

_HYP = dict(
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)


def _budget(pre_push: int, nightly: int) -> int:
    profile = (
        os.environ.get("DECISIONS_PROPERTY_PROFILE")
        or os.environ.get("CLAIM_EFFECT_PROFILE")
        or ""
    ).strip().lower()
    return nightly if profile in {"nightly", "slow"} else pre_push


@hyp_settings(max_examples=_budget(20, 60), **_HYP)
@given(
    attempts=st.integers(min_value=0, max_value=5),
    age_hours=st.integers(min_value=0, max_value=48),
    gated=st.booleans(),
    enabled=st.booleans(),
    status=st.sampled_from(["resume_pending", "running", "waiting", "cancelled", "completed"]),
)
def test_eligibility_rules(attempts, age_hours, gated, enabled, status):
    now = datetime(2027, 1, 2, 17, 0, tzinfo=timezone.utc).timestamp()
    interrupted = datetime.fromtimestamp(now - age_hours * 3600, timezone.utc).isoformat()
    decision = resume_eligibility(
        {
            "status": status,
            "attempts": attempts,
            "interrupted_at": interrupted,
            "waiting_on_gate": gated,
        },
        now=now,
        window_seconds=6 * 3600,
        max_attempts=DEFAULT_MAX_AUTO_RESUMES,
        enabled=enabled,
    )
    expect = (
        enabled
        and not gated
        and status not in {"waiting", "cancelled", "completed"}
        and attempts < DEFAULT_MAX_AUTO_RESUMES
        and age_hours <= 6
    )
    assert decision["eligible"] is expect
    if not expect:
        assert decision["reason"]


def test_stale_relightsa_shape_is_not_eligible():
    decision = resume_eligibility(
        {
            "status": "running",
            "attempts": 0,
            "interrupted_at": "2026-12-30T07:00:06",
        },
        now=datetime(2027, 1, 2, 17, 0, tzinfo=timezone.utc).timestamp(),
    )
    assert decision["eligible"] is False
    assert "window" in decision["reason"]


def test_side_effect_unknown_receipt_does_not_resend():
    key = "resume-test-send-1"
    assert side_effect_decision(key, channel="telegram") == "send"
    assert side_effect_decision(key, channel="telegram") == "ask_user"
    complete_side_effect(key, "msg-9")
    assert side_effect_decision(key, channel="telegram") == "already_sent"
    assert claim_side_effect(key) == "already_sent"


def test_quit_mid_workflow_leaves_run_resumable_not_cancelled():
    from distr.core.db import get_session
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, AutoWorkflowStep

    with get_session() as db:
        workflow = AutoWorkflow(name="resume-wf", status="active")
        db.add(workflow)
        db.flush()
        step = AutoWorkflowStep(workflow_id=workflow.id, name="implement", position=0)
        db.add(step)
        db.flush()
        run = AutoWorkflowRun(
            workflow_id=workflow.id,
            status="running",
            current_step_id=step.id,
            started_at=datetime.utcnow(),
            run_data=json.dumps({"project_id": 1}),
        )
        db.add(run)
        db.commit()
        run_id = int(run.id)

    finalize_open_executions_on_exit()
    with get_session() as db:
        stored = db.get(AutoWorkflowRun, run_id)
        data = json.loads(stored.run_data or "{}")
        assert stored.status == "running"
        assert stored.completed_at is None
        assert data.get("resume_pending") is True
        assert stored.status != "cancelled"


def test_crash_mid_thread_turn_resumes_once_with_prior_output():
    from distr.core.db import Chat, get_session
    import distr.core.resume_recovery as recovery

    execution = {
        "status": "running",
        "backend_id": "pi",
        "turn_id": 7138,
        "started_at": datetime.utcnow().isoformat(),
        "streamed_output": "partial pi output",
        "activity": "editing db loader",
    }
    with get_session() as db:
        chat = Chat(title="crash thread", params=json.dumps({"development": {"execution": execution}}))
        db.add(chat)
        db.commit()
        chat_id = int(chat.id)

    calls = []
    recovery.THREAD_RESUME_HOOK = lambda entry: calls.append(entry) or True
    recovery.NOTICE_HOOK = lambda _notice: None
    try:
        report = recover_and_resume_on_startup()
        again = recover_and_resume_on_startup()
    finally:
        recovery.THREAD_RESUME_HOOK = None
        recovery.NOTICE_HOOK = None

    thread_resumes = [item for item in report["resumed"] if item["kind"] == "development_execution" and str(item["unit_id"]) == str(chat_id)]
    assert len(thread_resumes) == 1
    assert len([entry for entry in calls if str(entry.get("unit_id")) == str(chat_id)]) == 1
    prompt = thread_resume_prompt(execution)
    assert "partial pi output" in prompt
    assert "editing db loader" in prompt or "checkpoint" in prompt.lower()
    second = [item for item in again["resumed"] if item["kind"] == "development_execution" and str(item["unit_id"]) == str(chat_id)]
    assert second == []


def test_crash_mid_swarm_reruns_only_unfinished_children():
    from distr.core.db import Chat, get_session
    import distr.core.resume_recovery as recovery

    children = [
        {"id": "w-a", "status": "completed"},
        {"id": "w-b", "status": "completed"},
        {"id": "w-c", "status": "running"},
        {"id": "w-d", "status": "queued"},
    ]
    with get_session() as db:
        chat = Chat(
            title="swarm crash",
            params=json.dumps({
                "development": {
                    "execution": {"status": "running", "started_at": datetime.utcnow().isoformat()},
                    "subagents": children,
                }
            }),
        )
        db.add(chat)
        db.commit()
        chat_id = int(chat.id)

    seen = []
    recovery.THREAD_RESUME_HOOK = lambda _entry: True
    recovery.SWARM_RESUME_HOOK = lambda entry: seen.append(entry) or True
    recovery.NOTICE_HOOK = lambda _notice: None
    try:
        recover_and_resume_on_startup()
    finally:
        recovery.THREAD_RESUME_HOOK = None
        recovery.SWARM_RESUME_HOOK = None
        recovery.NOTICE_HOOK = None

    swarm = [item for item in seen if str(item.get("unit_id")) == str(chat_id)]
    assert swarm
    unfinished = set(swarm[0]["inputs"]["unfinished"])
    finished = set(swarm[0]["inputs"]["finished"])
    assert unfinished == {"w-c", "w-d"}
    assert finished == {"w-a", "w-b"}


def test_old_november_workflow_is_declined_not_resumed():
    from distr.core.db import get_session
    from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, AutoWorkflowStep
    import distr.core.resume_recovery as recovery

    old = datetime.utcnow() - timedelta(days=40)
    with get_session() as db:
        workflow = AutoWorkflow(name="old-wf", status="active")
        db.add(workflow)
        db.flush()
        step = AutoWorkflowStep(workflow_id=workflow.id, name="implement", position=0)
        db.add(step)
        db.flush()
        run = AutoWorkflowRun(
            workflow_id=workflow.id,
            status="running",
            current_step_id=step.id,
            started_at=old,
            run_data=json.dumps({"interrupted_at": old.isoformat()}),
        )
        db.add(run)
        db.commit()
        run_id = int(run.id)

    recovery.NOTICE_HOOK = lambda _notice: None
    try:
        report = recover_and_resume_on_startup()
    finally:
        recovery.NOTICE_HOOK = None
    declined = [item for item in report["declined"] if item["kind"] == "workflow_run" and str(item["unit_id"]) == str(run_id)]
    resumed = [item for item in report["resumed"] if item["kind"] == "workflow_run" and str(item["unit_id"]) == str(run_id)]
    assert declined
    assert not resumed
    assert "window" in declined[0]["reason"]
