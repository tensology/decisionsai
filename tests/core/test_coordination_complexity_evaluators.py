from copy import deepcopy

import pytest

from distr.core.project_cli_backends import model_policy
from distr.core.workflow import coordination_plan as cp
from tests.core.test_workflow_coordination_plan import _fake_free_validators, _workflow


def _settings():
    result = {}
    for level in ("low", "medium", "high"):
        result.update({
            f"project_cli_{level}_backend": "pi",
            f"project_cli_{level}_model_provider": "openrouter",
            f"project_cli_{level}_model": f"example/{level}-model",
        })
    return result


def _route(route):
    return route.get("backend"), route.get("model_provider"), route.get("model")


@pytest.fixture
def no_free_discovery(monkeypatch):
    def fail(*args, **kwargs):
        raise AssertionError("Evaluator must not search for free or local models")

    monkeypatch.setattr(cp, "_free_validator_candidates", fail)


@pytest.mark.parametrize("level", ["low", "medium", "high"])
@pytest.mark.parametrize("auto", [False, True])
def test_evaluators_use_ticket_complexity_setting(monkeypatch, no_free_discovery, level, auto):
    monkeypatch.setattr(
        "distr.core.project_cli_backends.models_catalog.pi_cli_models", lambda settings: []
    )
    workflow = _workflow()
    workflow.run_settings = {
        "adaptive_multi_model_enabled": True,
        "auto_route_models": auto,
        "prefer_free_local": False,
        "ui_local_first": True,
    }
    settings = _settings()
    model = settings[f"project_cli_{level}_model"]
    monkeypatch.setattr(
        model_policy,
        "apply_auto_step_role_policy",
        lambda route, **kwargs: {
            **route,
            "backend": "pi",
            "model_provider": "openrouter",
            "model": model,
        },
    )
    plan = cp.build_run_coordination_plan(
        workflow,
        {"ticket_complexity": level, "execution_route": {"complexity": "medium"},
         "risk_profile": {"level": "high"}},
        settings=settings,
    )
    expected = ("pi", "openrouter", model)
    review = plan["assignments"]["13"]
    assert len(review["evaluation_routes"]) == 2
    assert review["review_mode"] == "dual"
    assert all(_route(item) == expected for item in review["evaluation_routes"])

    revised, _ = cp.revise_plan_after_step(
        plan,
        completed_step_id=12,
        next_step_id=13,
        passed=True,
        reason="done",
        settings=settings,
        actual_route=dict(plan["assignments"]["12"]["primary_route"]),
    )
    assert _route(revised["assignments"]["13"]["primary_route"]) == expected
    assert [_route(item) for item in revised["assignments"]["13"]["evaluation_routes"]] == [expected, expected]


def test_replanning_reads_current_complexity_setting(no_free_discovery):
    settings = _settings()
    workflow = _workflow()
    workflow.run_settings = {"adaptive_multi_model_enabled": True}
    plan = cp.build_run_coordination_plan(
        workflow, {"ticket_complexity": "medium"}, settings=settings
    )
    settings["project_cli_medium_model"] = "example/updated"
    previous = deepcopy(plan["assignments"]["13"]["primary_route"])
    local = {"backend": "pi", "model_provider": "ollama", "model": "qwen4:latest"}
    plan["assignments"]["13"]["evaluation_routes"] = [local]
    revised, _ = cp.revise_plan_after_step(
        plan, completed_step_id=12, next_step_id=13, passed=True,
        reason="done", settings=settings, actual_route=previous,
    )
    for route in [revised["assignments"]["13"]["primary_route"],
                  *revised["assignments"]["13"]["evaluation_routes"]]:
        assert _route(route) == ("pi", "openrouter", "example/updated")


def test_review_replanning_replaces_previous_route(no_free_discovery):
    settings = _settings()
    workflow = _workflow()
    workflow.run_settings = {"adaptive_multi_model_enabled": True}
    plan = cp.build_run_coordination_plan(workflow, {"ticket_complexity": "low"}, settings=settings)
    old = {"backend": "pi", "model_provider": "openrouter", "model": "example/previous-model"}
    plan["assignments"]["13"]["primary_route"] = dict(old)
    revised, revision = cp.revise_plan_after_step(
        plan, completed_step_id=12, next_step_id=13, passed=True,
        reason="done", settings=settings, actual_route=old,
    )
    assert revision["route_changed"] is True
    assert _route(revised["assignments"]["13"]["primary_route"]) == ("pi", "openrouter", "example/low-model")


@pytest.mark.parametrize("configured", [
    {},
    {"project_cli_medium_backend": "pi", "project_cli_medium_model_provider": "ollama",
     "project_cli_medium_model": "qwen4:latest"},
    {"project_cli_medium_backend": "pi", "project_cli_medium_model_provider": "openrouter",
     "project_cli_medium_model": "example/model:free"},
    {"project_cli_medium_backend": "codex", "project_cli_medium_model": "auto"},
])
def test_missing_or_local_complexity_route_never_discovers_local_evaluator(no_free_discovery, configured):
    workflow = _workflow()
    workflow.run_settings = {"adaptive_multi_model_enabled": True, "prefer_free_local": False}
    plan = cp.build_run_coordination_plan(workflow, {}, settings=configured)
    evaluators = plan["assignments"]["13"]["evaluation_routes"]
    assert evaluators
    assert all(
        _route(item) == ("pi", "openrouter", "deepseek/deepseek-v4.1-flash-1214")
        for item in evaluators
    )


@pytest.mark.parametrize("workflow_policy,step_policy", [
    ({"prefer_free_local": True}, {}),
    ({"prefer_local": True}, {}),
    ({"free_only": True}, {}),
    ({"preference": "free_local"}, {}),
    ({"prefer_free_local": False}, {"prefer_local": True}),
])
def test_explicit_free_local_opt_in_preserves_previous_evaluators(monkeypatch, workflow_policy, step_policy):
    monkeypatch.setattr(cp, "_free_validator_candidates", _fake_free_validators)
    workflow = _workflow()
    workflow.run_settings = {"adaptive_multi_model_enabled": True, **workflow_policy}
    workflow.steps[2].config = {"step_role": "review", "model_policy": step_policy}
    primary = {
        "backend": "pi", "model_provider": "openrouter",
        "model": "deepseek/deepseek-v4.1-flash-1214", "complexity": "medium",
    }
    plan = cp.build_run_coordination_plan(workflow, {"execution_route": primary}, settings=_settings())
    review = plan["assignments"]["13"]
    assert "evaluator_complexity" not in review
    assert _route(review["evaluation_routes"][0]) == ("pi", "ollama", "qwen4")

    revised, _ = cp.revise_plan_after_step(
        plan, completed_step_id=12, next_step_id=13, passed=True,
        reason="done", settings=_settings(), actual_route=primary,
    )
    assert _route(revised["assignments"]["13"]["primary_route"]) == ("pi", "ollama", "qwen4")


def test_step_can_disable_workflow_free_local_preference(monkeypatch):
    monkeypatch.setattr(cp, "_free_validator_candidates", _fake_free_validators)
    workflow = _workflow()
    workflow.run_settings = {"adaptive_multi_model_enabled": True, "prefer_free_local": True}
    workflow.steps[2].config = {"step_role": "review", "model_policy": {"prefer_free_local": False}}
    plan = cp.build_run_coordination_plan(workflow, {}, settings=_settings())
    assert _route(plan["assignments"]["13"]["evaluation_routes"][0]) == (
        "pi", "openrouter", "example/medium-model"
    )
