"""Routine low-risk workflows skip checkpoints; heavy/risk/ask-me keep them."""

from __future__ import annotations

from types import SimpleNamespace

from distr.core.workflow import run_briefing
from distr.core.workflow.run_briefing import (
    human_checkpoint_enabled,
    routine_low_risk_workflow,
)


def test_routine_classification_allows_plain_low_risk_work():
    assert routine_low_risk_workflow(
        risk_text="Fix the button label on the settings page",
        workflow_text="Development",
        steps=[SimpleNamespace(name="Implement", description="", instruction="Change the label", wait_for_continue=False)],
    ) is True


def test_routine_classification_rejects_risk_heavy_and_explicit_asks():
    assert routine_low_risk_workflow(
        risk_text="Drop the orders table in production",
        workflow_text="Development",
    ) is False
    assert routine_low_risk_workflow(
        risk_text="Fix the button label",
        workflow_text="Development",
        ticket_complexity="critical",
    ) is False
    assert routine_low_risk_workflow(
        risk_text="Fix the button label",
        workflow_text="Development",
        workflow_weight="heavy",
    ) is False
    assert routine_low_risk_workflow(
        risk_text="Fix the button label",
        workflow_text="Development",
        requested_policy={"approval_before_roles": ["deployment"]},
    ) is False
    assert routine_low_risk_workflow(
        risk_text="Fix the button label",
        workflow_text="Development - ask me before changing anything",
    ) is False
    assert routine_low_risk_workflow(
        risk_text="Fix the button label",
        workflow_text="Development",
        steps=[SimpleNamespace(name="Check with owner", instruction="Please clarify the scope", wait_for_continue=True)],
    ) is False


def test_routine_low_risk_run_skips_checkpoints_when_setting_on(monkeypatch):
    monkeypatch.setattr(run_briefing, "routine_checkpoint_skip_enabled", lambda: True)
    assert human_checkpoint_enabled({"routine_low_risk": True, "run_settings": {"human_checkpoints": True}}) is False


def test_routine_run_pauses_again_when_owner_turns_setting_off(monkeypatch):
    monkeypatch.setattr(run_briefing, "routine_checkpoint_skip_enabled", lambda: False)
    assert human_checkpoint_enabled({"routine_low_risk": True, "run_settings": {"human_checkpoints": True}}) is True


def test_heavy_or_explicit_runs_still_pause_by_default(monkeypatch):
    monkeypatch.setattr(run_briefing, "routine_checkpoint_skip_enabled", lambda: True)
    assert human_checkpoint_enabled({"routine_low_risk": False, "run_settings": {"human_checkpoints": True}}) is True
    assert human_checkpoint_enabled({"run_settings": {"human_checkpoints": True}}) is True
    assert human_checkpoint_enabled({"routine_low_risk": True, "skip_human_checkpoints": True}) is False
    assert human_checkpoint_enabled({"routine_low_risk": True, "run_settings": {"human_checkpoints": False}}) is False


def test_routine_checkpoint_skip_setting_reads_db(monkeypatch):
    monkeypatch.setattr("distr.core.settings.load_settings_from_db",
                        lambda: {"workflow_routine_skip_checkpoints": False})
    assert run_briefing.routine_checkpoint_skip_enabled() is False
    monkeypatch.setattr("distr.core.settings.load_settings_from_db",
                        lambda: {"workflow_routine_skip_checkpoints": True})
    assert run_briefing.routine_checkpoint_skip_enabled() is True


def test_thread_permission_modes_control_routine_checkpoint_skip(monkeypatch):
    monkeypatch.setattr(run_briefing, "routine_checkpoint_skip_enabled", lambda: False)
    assert human_checkpoint_enabled({
        "routine_low_risk": True, "thread_permission_mode": "standard",
        "run_settings": {"human_checkpoints": True},
    }) is True
    assert human_checkpoint_enabled({
        "routine_low_risk": True, "thread_permission_mode": "trusted",
        "run_settings": {"human_checkpoints": True},
    }) is False

    monkeypatch.setattr(run_briefing, "routine_checkpoint_skip_enabled", lambda: True)
    assert human_checkpoint_enabled({
        "routine_low_risk": True, "thread_permission_mode": "careful",
        "run_settings": {"human_checkpoints": True},
    }) is True
