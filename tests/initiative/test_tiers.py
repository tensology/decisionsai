"""Tests for permission tier helpers (R2)."""

from distr.core.initiative.tiers import (
    PermissionTier,
    boundary_minimum_tier,
    configured_tier_for_action,
    effective_permission_tier,
)


def test_boundary_minimum_escalates_when_ask_file():
    b = {"initiative_ask_file_changes": True}
    assert boundary_minimum_tier("file_change", b) == PermissionTier.ESCALATE


def test_boundary_minimum_zero_when_no_ask():
    b = {"initiative_ask_file_changes": False}
    assert boundary_minimum_tier("file_change", b) == PermissionTier.SILENT


def test_effective_maxes_configured_and_boundary():
    boundaries = {
        "initiative_allow_routine_tasks": False,
        "initiative_ask_file_changes": True,
    }
    settings = {"initiative_tier_file_change": PermissionTier.NOTIFY}
    eff = effective_permission_tier("file_change", boundaries, settings)
    assert eff == PermissionTier.ESCALATE


def test_routine_requires_approve_when_allowed():
    boundaries = {"initiative_allow_routine_tasks": True}
    eff = effective_permission_tier("routine_task", boundaries, {})
    assert eff == PermissionTier.APPROVE
    assert configured_tier_for_action("routine_task", boundaries, {}) == PermissionTier.APPROVE
    assert boundary_minimum_tier("routine_task", boundaries) == PermissionTier.APPROVE


def test_default_notify_floor_does_not_lower_routine_approve():
    boundaries = {"initiative_allow_routine_tasks": True}
    settings = {"initiative_default_tier": PermissionTier.NOTIFY}
    eff = effective_permission_tier("routine_task", boundaries, settings)
    assert eff == PermissionTier.APPROVE


def test_routine_approve_floor_overrides_silent_setting():
    boundaries = {"initiative_allow_routine_tasks": True}
    settings = {"initiative_tier_routine_task": PermissionTier.SILENT}
    eff = effective_permission_tier("routine_task", boundaries, settings)
    assert eff == PermissionTier.APPROVE


def test_external_comm_stays_approve_with_default_notify_floor():
    boundaries = {"initiative_ask_external_comms": False}
    settings = {"initiative_default_tier": PermissionTier.NOTIFY}
    eff = effective_permission_tier("external_comms", boundaries, settings)
    assert eff == PermissionTier.APPROVE


def test_own_posture_lowers_allowed_work_actions_to_notify_but_keeps_comms_gated():
    boundaries = {
        "initiative_allow_routine_tasks": True,
        "initiative_allow_workflow_start": True,
        "initiative_allow_project_cli": True,
        "initiative_allow_ticket_lane_moves": True,
        "initiative_ask_file_changes": False,
        "initiative_ask_external_comms": True,
        "initiative_ask_sensitive": True,
    }
    settings = {"initiative_level": "own"}
    assert effective_permission_tier("routine_task", boundaries, settings) == PermissionTier.NOTIFY
    assert effective_permission_tier("workflow_start", boundaries, settings) == PermissionTier.NOTIFY
    assert effective_permission_tier("project_cli_task", boundaries, settings) == PermissionTier.NOTIFY
    assert effective_permission_tier("ticket_lane_move", boundaries, settings) == PermissionTier.NOTIFY
    assert effective_permission_tier("file_change", boundaries, settings) == PermissionTier.NOTIFY
    assert effective_permission_tier("external_comms", boundaries, settings) == PermissionTier.ESCALATE
    assert effective_permission_tier("sensitive", boundaries, settings) == PermissionTier.ESCALATE
