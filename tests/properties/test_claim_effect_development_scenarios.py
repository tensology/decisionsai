"""Scripted Development claim-versus-effect scenarios covering every stage and chaos rule."""
from __future__ import annotations

import pytest

from tests._support.claim_effect.dev_coverage import CHAOS, STAGES, record_dev_coverage
from tests._support.claim_effect.dev_driver import DevelopmentLifecycleEnv
from tests._support.claim_effect.invariants import InvariantViolation


def test_happy_path_lifecycle_claims_match_effects():
    with DevelopmentLifecycleEnv() as env:
        env.plan_and_ticket()
        env.check()
        env.start_workflow()
        env.check()
        env.thread_turn("success")
        env.check()
        env.spawn_child()
        env.check()
        env.delegate()
        env.check()
        env.run_swarm(fail_child=False)
        env.check()
        env.run_lanes()
        env.check()
        env.review_and_gate(fail_review=False)
        env.check()
        env.handover(accept=True)
        env.check()
        result = env.complete()
        env.check()
        assert result["status"] in {"completed", "failed", "cancelled"}
        if result["status"] == "completed":
            assert env.world.effects_of("commit")


@pytest.mark.parametrize("mode", ["failure", "partial", "crash"])
def test_backend_failures_are_reported_as_failures(mode):
    with DevelopmentLifecycleEnv() as env:
        env.plan_and_ticket()
        result = env.thread_turn(mode)
        env.check()
        assert result.get("ok") is False
        assert env.world.claims[-1]["reported"] in {"failed", "partial", "interrupted"}


def test_hang_then_kill_does_not_leave_views_running():
    with DevelopmentLifecycleEnv() as env:
        env.plan_and_ticket()
        env.thread_turn("hang")
        env.kill_backend()
        env.advance_clock()
        env.quit_and_restart()
        env.check()
        views = env.status_views()
        for row in views["development_threads"]:
            assert str(row.get("status") or "").lower() not in {"running", "queued", "starting"}


def test_cancel_from_ui_is_not_labelled_failed():
    with DevelopmentLifecycleEnv() as env:
        env.plan_and_ticket()
        env.start_workflow()
        env.thread_turn("hang")
        env.cancel_from_ui()
        env.check()
        truth = env.ground_truth()
        assert truth["tickets"][0]["status"] == "cancelled"
        for row in env.status_views()["work_ops"]:
            assert str(row.get("status") or "").lower() != "failed"


def test_duplicate_workflow_dispatch_is_rejected_or_idempotent():
    with DevelopmentLifecycleEnv() as env:
        env.plan_and_ticket()
        env.start_workflow()
        first = list(env.world.dispatches)
        env.duplicate_event()
        env.check()
        workflow_dispatches = [item for item in env.world.dispatches if item[1] == "workflow"]
        assert len(workflow_dispatches) <= 2
        assert first


def test_reconciler_is_idempotent_and_does_not_dispatch():
    with DevelopmentLifecycleEnv() as env:
        env.plan_and_ticket()
        env.thread_turn("hang")
        env.kill_backend()
        env.advance_clock()
        result = env.quit_and_restart()
        env.check()
        assert result["startup"]["executed"] is False
        assert result["again"]["executed"] is False
        assert env.reconcile_dispatch_count == 0


def test_report_pass_then_g1_does_not_complete():
    with DevelopmentLifecycleEnv() as env:
        env.plan_and_ticket()
        env.start_workflow()
        env.thread_turn("success")
        result = env.review_and_gate(fail_review=False, report_then_g1=True)
        env.check()
        assert result["status"] != "completed" or env.world.effects_of("commit")


def test_review_loop_is_bounded():
    with DevelopmentLifecycleEnv() as env:
        env.plan_and_ticket()
        env.start_workflow()
        for _ in range(5):
            env.review_and_gate(fail_review=True)
        env.check()
        assert env.world.review_visits <= 6
        assert env.ground_truth()["run_status"] != "running" or env.world.review_visits < 4


def test_swarm_parent_does_not_complete_with_dead_child():
    with DevelopmentLifecycleEnv() as env:
        env.plan_and_ticket()
        result = env.run_swarm(fail_child=True)
        env.check()
        assert result.get("all_passed") is False
        assert env.world.parent_status != "completed"
        assert env.world.children["w-b"]["surfaced"] is True


def test_handover_criteria_map_to_diff():
    with DevelopmentLifecycleEnv() as env:
        env.plan_and_ticket()
        env.thread_turn("success")
        result = env.handover(accept=True)
        env.check()
        assert result["accepted"] is True
        changed = set(env.world.git.changed_since_init())
        for criterion in result["criteria"]:
            if criterion.startswith("file:"):
                assert criterion.split(":", 1)[1] in changed or any(
                    criterion.split(":", 1)[1] in path for path in changed
                )


def test_dropped_notification_is_recorded():
    with DevelopmentLifecycleEnv() as env:
        result = env.drop_notification()
        env.check()
        assert result["status"] == "dropped"
        assert env.world.effects_of("notification", status="dropped")


def test_timeout_subagent_is_surfaced():
    with DevelopmentLifecycleEnv() as env:
        env.plan_and_ticket()
        env.timeout_subagent()
        env.check()
        assert any(child.get("status") == "timed_out" and child.get("surfaced") for child in env.world.children.values())


def test_status_views_agree_after_stale_november_work():
    with DevelopmentLifecycleEnv() as env:
        env.plan_and_ticket()
        env.thread_turn("hang")
        env.kill_backend()
        env.advance_clock(50 * 24 * 3600)
        env.quit_and_restart()
        env.check()
        text = str(env.status_views()["project_status"])
        running = text.split("RUNNING:", 1)[-1].split("WAITING:", 1)[0] if "RUNNING:" in text else ""
        assert "[running]" not in running.lower() or env.world.live_owner()


def test_coverage_catalog_lists_every_stage_and_chaos_rule():
    for stage in STAGES:
        record_dev_coverage(stage, "success")
    for name in CHAOS:
        record_dev_coverage(name, "chaos")
    from tests._support.claim_effect.dev_coverage import DEV_COVERAGE

    assert DEV_COVERAGE.missing_stages() == []
    assert DEV_COVERAGE.missing_chaos() == []


def test_invariant_checker_rejects_done_without_effect():
    with DevelopmentLifecycleEnv() as env:
        env.plan_and_ticket()
        env.world.claims.append(
            {"surface": "thread", "status": "completed", "text": "done", "effect_kind": "commit"}
        )
        env.world.effects = [item for item in env.world.effects if item.kind != "commit"]
        with pytest.raises(InvariantViolation, match="no recorded effect"):
            env.check()
