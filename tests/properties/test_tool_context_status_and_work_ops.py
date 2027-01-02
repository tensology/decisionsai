"""Hypothesis properties for injected tool context, status routing, and work_ops.

Pre-push keeps a small example budget. Nightly raises the budget through
CLAIM_EFFECT_PROFILE / DECISIONS_PROPERTY_PROFILE.
"""
from __future__ import annotations

import inspect
import os
import time
from typing import Any, Optional

import pytest
from hypothesis import HealthCheck, given, settings as hyp_settings
from hypothesis import strategies as st
from langchain.tools import BaseTool
from pydantic import BaseModel, Field
from pydantic_core import PydanticUndefined

from distr.core.agent.services.llm.base_service import BaseLLMService
from distr.core.agent.tool_relevance import (
    is_base_jump_flight_intent,
    offered_tool_names_for_text,
)
from distr.core.agent.tools.input.base_jump_flight import BaseJumpFlightTool
from distr.core.agent.tools.step_runner.workflow_tools import GetProjectStatusTool
from distr.core.kanban.work_ops import format_age, reconcile_work_status_item
from distr.core.work_status_reconcile import classify_progress_item, summarize_progress_items

_HYP = dict(
    deadline=None,
    database=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)

INJECTED = BaseLLMService.INJECTED_TOOL_CONTEXT_KEYS


def _budget(pre_push: int, nightly: int) -> int:
    profile = (
        os.environ.get("DECISIONS_PROPERTY_PROFILE")
        or os.environ.get("CLAIM_EFFECT_PROFILE")
        or ""
    ).strip().lower()
    return nightly if profile in {"nightly", "slow"} else pre_push


def _schema_fields(tool) -> dict:
    return BaseLLMService._schema_fields(tool)


def _dummy_for_field(field) -> Any:
    annotation = getattr(field, "annotation", str)
    origin = getattr(annotation, "__origin__", None)
    args = getattr(annotation, "__args__", ())
    if origin is Optional or (origin is getattr(__import__("typing"), "Union", None) and type(None) in args):
        inner = next((arg for arg in args if arg is not type(None)), str)
        annotation = inner
        origin = getattr(annotation, "__origin__", None)
        args = getattr(annotation, "__args__", ())
    if origin is getattr(__import__("typing"), "Literal", None) and args:
        return args[0]
    if annotation in {int, Optional[int]}:
        return 1
    if annotation in {float, Optional[float]}:
        return 1.0
    if annotation in {bool, Optional[bool]}:
        return False
    if origin in {list, tuple}:
        return []
    if origin is dict:
        return {}
    return "test"


def valid_args_for_tool(tool) -> dict[str, Any]:
    """Build a best-effort valid argument dict from the tool schema and _run signature."""
    args: dict[str, Any] = {}
    fields = _schema_fields(tool)
    for name, field in fields.items():
        required = False
        checker = getattr(field, "is_required", None)
        if callable(checker):
            required = bool(checker())
        elif getattr(field, "default", PydanticUndefined) is PydanticUndefined:
            required = True
        if required:
            args[name] = _dummy_for_field(field)
    try:
        params = inspect.signature(tool._run).parameters
    except (TypeError, ValueError):
        return args
    for name, param in params.items():
        if name == "self" or param.kind in (inspect.Parameter.VAR_KEYWORD, inspect.Parameter.VAR_POSITIONAL):
            continue
        if name not in args and param.default is inspect.Parameter.empty:
            args[name] = "test"
    if getattr(tool, "name", "") == "base_jump_flight":
        args.setdefault("action", "status")
    if getattr(tool, "name", "") == "execute_code":
        args["code"] = "result = 1"
    if getattr(tool, "name", "") == "get_project_status":
        args.setdefault("project_name", "")
    return args


def _unexpected_kwarg_error(exc: BaseException) -> bool:
    text = str(exc).lower()
    return isinstance(exc, TypeError) and (
        "unexpected keyword" in text or "got an unexpected keyword argument" in text
    )


@pytest.fixture(scope="module")
def registered_tools():
    from distr.core.agent.tools.loader import load_tools

    tools = load_tools()
    names = {tool.name for tool in tools}
    assert "base_jump_flight" in names
    assert "get_project_status" in names
    assert "work_ops" in names
    return tools


_injected_strategy = st.fixed_dictionaries(
    {},
    optional={
        "last_user_message": st.text(max_size=48),
        "is_telegram_request": st.booleans(),
        "_turn_image_snapshot": st.tuples(st.none() | st.text(max_size=12)),
        "text": st.text(max_size=24),
    },
)


@hyp_settings(max_examples=_budget(2, 8), **_HYP)
@given(injected=_injected_strategy)
def test_every_registered_tool_accepts_injected_context_without_unexpected_kwargs(registered_tools, injected):
    """Registry-wide: valid args plus injected context never raise unexpected-keyword TypeError."""
    for tool in registered_tools:
        payload = valid_args_for_tool(tool)
        payload.update(injected)
        try:
            normalized = BaseLLMService._normalize_tool_kwargs(tool, payload)
        except TypeError as exc:
            assert not _unexpected_kwarg_error(exc), f"{tool.name}: {exc}"
            continue
        schema_fields = _schema_fields(tool)
        named = set()
        allow_var = False
        try:
            params = inspect.signature(tool._run).parameters
            named = {
                name
                for name, param in params.items()
                if name != "self" and param.kind not in (
                    inspect.Parameter.VAR_KEYWORD,
                    inspect.Parameter.VAR_POSITIONAL,
                )
            }
            allow_var = any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params.values())
        except (TypeError, ValueError):
            pass
        for key in normalized:
            if key in INJECTED:
                assert BaseLLMService._tool_accepts_injected_context(tool, key), (
                    f"{tool.name} received undeclared injected context {key}"
                )
                continue
            if schema_fields:
                assert key in schema_fields or key in named, (
                    f"{tool.name} passed undeclared arg {key} to _run"
                )
            else:
                assert allow_var or key in named, f"{tool.name} passed unknown arg {key}"
        try:
            inspect.signature(tool._run).bind(**normalized)
        except TypeError as exc:
            raise AssertionError(f"{tool.name} normalized args do not bind: {exc}") from exc
        try:
            tool._run(**normalized)
        except Exception as exc:
            assert not _unexpected_kwarg_error(exc), f"{tool.name}: {exc}"


class _StrictInput(BaseModel):
    query: str = Field(description="required query")
    limit: int = 5


class _StrictTool(BaseTool):
    name: str = "synthetic_strict"
    description: str = "strict"
    args_schema: type[BaseModel] = _StrictInput

    def _run(self, query: str, limit: int = 5) -> str:
        return f"{query}:{limit}"


class _KwargsInput(BaseModel):
    query: str = "hello"


class _KwargsTool(BaseTool):
    name: str = "synthetic_kwargs"
    description: str = "kwargs"
    args_schema: type[BaseModel] = _KwargsInput

    def _run(self, query: str = "hello", **kwargs) -> str:
        return query


class _RequiredOnlyTool(BaseTool):
    name: str = "synthetic_required"
    description: str = "required"

    def _run(self, path: str) -> str:
        return path


@hyp_settings(max_examples=_budget(12, 40), **_HYP)
@given(
    query=st.text(min_size=1, max_size=20),
    limit=st.integers(min_value=1, max_value=9),
    injected=_injected_strategy,
    use_kwargs=st.booleans(),
    optional_limit=st.booleans(),
)
def test_synthetic_tool_signatures_drop_undeclared_injected_context(
    query, limit, injected, use_kwargs, optional_limit
):
    tool = _KwargsTool() if use_kwargs else _StrictTool()
    payload = {"query": query, **injected}
    if optional_limit and not use_kwargs:
        payload["limit"] = limit
    normalized = BaseLLMService._normalize_tool_kwargs(tool, payload)
    schema_fields = set(_schema_fields(tool))
    for key in normalized:
        if key in INJECTED:
            # **kwargs tools may receive injected context; strict signatures may not.
            assert use_kwargs or key in schema_fields
        else:
            assert key in schema_fields
    try:
        tool._run(**normalized)
    except TypeError as exc:
        raise AssertionError(f"synthetic tool raised {exc}") from exc

    required = _RequiredOnlyTool()
    required_payload = {"path": query or "x", **injected}
    required_normalized = BaseLLMService._normalize_tool_kwargs(required, required_payload)
    assert "last_user_message" not in required_normalized
    assert "is_telegram_request" not in required_normalized
    required._run(**required_normalized)


_STATUS_CORES = (
    "what's in flight",
    "whats in flight",
    "what is in flight",
    "what's running",
    "what is running",
    "what's in progress",
    "what is in progress",
    "what's on the go",
    "what is on the go",
)
_FILLER = ("", "please ", "hey ", "can you tell me ", "right now ")
_PUNCT = ("", "?", "??", ".", "!")
_CASE = (str.lower, str.upper, str.title, lambda s: s)


@hyp_settings(max_examples=_budget(16, 60), **_HYP)
@given(
    core=st.sampled_from(_STATUS_CORES),
    filler=st.sampled_from(_FILLER),
    punct=st.sampled_from(_PUNCT),
    caser=st.sampled_from(_CASE),
)
def test_status_phrasings_never_select_base_jump_flight(core, filler, punct, caser):
    text = caser(f"{filler}{core}{punct}")
    offered = offered_tool_names_for_text(
        text,
        available=["base_jump_flight", "get_project_status", "work_ops", "development_control", "terminal_overview"],
    )
    assert "base_jump_flight" not in offered
    assert any(name in offered for name in ("get_project_status", "work_ops", "development_control"))
    assert not is_base_jump_flight_intent(text)


_FLIGHT_CORES = (
    "start a flight plan watching Codex",
    "pause the flight plan",
    "resume the base jump flight plan",
    "stop base jump",
    "check the basejump flight plan status",
    "start base_jump_flight",
)


@hyp_settings(max_examples=_budget(8, 24), **_HYP)
@given(
    core=st.sampled_from(_FLIGHT_CORES),
    filler=st.sampled_from(_FILLER),
    punct=st.sampled_from(_PUNCT),
)
def test_genuine_flight_phrasings_can_select_base_jump_flight(core, filler, punct):
    text = f"{filler}{core}{punct}"
    assert is_base_jump_flight_intent(text)
    offered = offered_tool_names_for_text(
        text,
        available=["base_jump_flight", "get_project_status", "work_ops"],
    )
    assert "base_jump_flight" in offered


@hyp_settings(max_examples=_budget(12, 40), **_HYP)
@given(
    project_name=st.one_of(st.none(), st.just(""), st.text(max_size=24)),
    text=st.one_of(st.none(), st.just(""), st.text(max_size=40)),
    extra=st.dictionaries(st.sampled_from(["text", "last_user_message", "foo"]), st.text(max_size=12), max_size=3),
)
def test_get_project_status_absent_empty_or_freetext_never_raises(project_name, text, extra):
    tool = GetProjectStatusTool()
    payload = dict(extra)
    if project_name is not None:
        payload["project_name"] = project_name
    if text is not None:
        payload["text"] = text
    try:
        normalized = BaseLLMService._normalize_tool_kwargs(tool, payload)
    except TypeError as exc:
        message = str(exc)
        assert "Invalid arguments for tool 'get_project_status'" in message
        assert "Retry with only these parameters" in message
        return
    try:
        result = tool._run(**normalized)
    except Exception as exc:
        raise AssertionError(f"get_project_status raised {type(exc).__name__}: {exc}") from exc
    assert isinstance(result, str) and result.strip()


def test_base_jump_flight_build_rpc_ignores_injected_context():
    tool = BaseJumpFlightTool()
    method, params = tool._build_rpc(action="status", last_user_message="What's in flight?", is_telegram_request=True)
    assert method == "flight_status"
    assert "last_user_message" not in params


_LANES = ("Backlog", "In Progress", "QA", "Complete", "Done", "Archived", "Cancelled")
_LIFE = (
    "ticket_created",
    "executing",
    "execution_failed",
    "awaiting_reply_review",
    "reply_sent",
    "cancelled",
)
_RUNS = ("running", "waiting", "queued", "completed", "failed", "cancelled")
_TICKET_WF = ("", "running", "waiting", "queued", "completed", "failed", "cancelled")


@hyp_settings(max_examples=_budget(20, 80), **_HYP)
@given(
    ticket_present=st.booleans(),
    lane=st.sampled_from(_LANES),
    life_status=st.sampled_from(_LIFE),
    run_status=st.one_of(st.none(), st.sampled_from(_RUNS)),
    ticket_wf=st.sampled_from(_TICKET_WF),
    thread_archived=st.booleans(),
    board_archived=st.booleans(),
    include_failures=st.booleans(),
    created_at=st.floats(min_value=1_700_000_000, max_value=1_800_000_000, allow_nan=False, allow_infinity=False),
)
def test_in_flight_view_hides_deleted_archived_terminal_and_never_calls_cancelled_failed(
    ticket_present,
    lane,
    life_status,
    run_status,
    ticket_wf,
    thread_archived,
    board_archived,
    include_failures,
    created_at,
):
    now = created_at + 3600
    lifecycle = {
        "ticket_id": 42,
        "issue_key": "ACME-42",
        "status": life_status,
        "created_at": created_at,
        "updated_at": created_at + 10,
        "execution_kind": "cli",
    }
    ticket = None
    if ticket_present:
        ticket = {
            "id": 42,
            "title": "Fix login",
            "lane": lane,
            "workflow_status": ticket_wf,
            "thread_archived": thread_archived,
            "board_archived": board_archived,
            "created_date": created_at,
            "modified_date": created_at + 20,
        }
    run = None if run_status is None else {"status": run_status, "started_at": created_at + 5, "completed_at": created_at + 30}
    item = reconcile_work_status_item(
        lifecycle,
        ticket,
        run,
        now=now,
        include_failures=include_failures,
    )
    terminal_lane = lane.lower() in {"complete", "done", "archived", "cancelled"}
    cancelled = (
        ticket_wf == "cancelled"
        or run_status == "cancelled"
        or life_status == "cancelled"
        or lane.lower() == "cancelled"
    )
    completed = (
        ticket_wf == "completed"
        or run_status == "completed"
        or life_status in {"awaiting_reply_review", "reply_sent"}
        or lane.lower() in {"complete", "done"}
    )
    if item is None:
        return
    assert item["age"]
    assert item["last_activity"]
    assert "ago" in item["age"] or item["age"] == "age unknown"
    if not ticket_present or thread_archived or board_archived or terminal_lane or cancelled or completed:
        raise AssertionError(f"in-flight view included hidden work: {item}")
    if cancelled:
        assert item["status"] != "failed"
    if item["status"] == "failed":
        assert include_failures
        assert not cancelled


def test_format_age_always_returns_label():
    assert format_age(None) == "age unknown"
    assert format_age(time.time() - 120).endswith("ago")


_PROGRESS_STATUSES = ("in_progress", "running", "waiting", "queued", "failed")


@hyp_settings(max_examples=_budget(20, 80), **_HYP)
@given(
    status=st.sampled_from(_PROGRESS_STATUSES),
    age_seconds=st.integers(min_value=0, max_value=120 * 24 * 3600),
    has_pid=st.booleans(),
    job_queue_live=st.booleans(),
    include_older_failures=st.booleans(),
)
def test_stale_in_progress_never_counts_as_running_and_old_failures_stay_hidden(
    status, age_seconds, has_pid, job_queue_live, include_older_failures
):
    now = 1_800_000_000.0
    stamp = now - age_seconds
    item = {
        "label": "CLI: stale candidate",
        "status": status,
        "created_at": stamp,
        "modified_date": stamp,
        "started_at": stamp,
        "completed_at": stamp if status == "failed" else None,
        "pid": os.getpid() if has_pid else None,
        "job_queue_live": job_queue_live and status == "running",
    }
    classified = classify_progress_item(
        item,
        now=now,
        live_window=30 * 60,
        failure_window=24 * 3600,
        include_older_failures=include_older_failures,
    )
    assert classified["age"]
    assert classified["last_activity"]
    assert "age " in classified["line"]
    live = classified["alive"]
    if status in {"in_progress", "running", "waiting"} and not live:
        assert classified["bucket"] == "stale"
        assert classified["bucket"] != "running"
    if status == "failed" and age_seconds > 24 * 3600 and not include_older_failures:
        assert classified["bucket"] == "older_failed"
        assert classified["include"] is False


@hyp_settings(max_examples=_budget(12, 40), **_HYP)
@given(
    stale_count=st.integers(min_value=1, max_value=5),
    old_fail_count=st.integers(min_value=1, max_value=8),
    recent_fail_count=st.integers(min_value=0, max_value=3),
)
def test_summary_counts_exclude_stale_running_and_old_failures(stale_count, old_fail_count, recent_fail_count):
    now = 1_800_000_000.0
    items = []
    for index in range(stale_count):
        stamp = now - (20 + index) * 24 * 3600
        items.append({
            "label": f"CLI: old {index}",
            "status": "in_progress",
            "modified_date": stamp,
            "created_date": stamp,
        })
    for index in range(old_fail_count):
        stamp = now - (3 + index) * 24 * 3600
        items.append({
            "label": f"Workflow fail {index}",
            "status": "failed",
            "started_at": stamp,
            "completed_at": stamp,
        })
    for index in range(recent_fail_count):
        stamp = now - 3600
        items.append({
            "label": f"Recent fail {index}",
            "status": "failed",
            "started_at": stamp,
            "completed_at": stamp,
        })
    summary = summarize_progress_items(items, now=now)
    assert summary["counts"]["running"] == 0
    assert summary["counts"]["stale"] == stale_count
    assert summary["counts"]["failed"] == recent_fail_count
    assert summary["counts"]["older_failed"] == old_fail_count
    for row in summary["running"] + summary["failed"] + summary["queued"]:
        assert row["age"]
        assert "age " in row["line"]


def test_paul_stale_cli_and_old_failures_shape():
    """Reproduce the live '3 running, 0 queued, 20 failed' data shape."""
    now = datetime_epoch("2027-01-02T16:06:00+00:00")
    items = [
        {"label": "CLI: Nov", "status": "in_progress", "modified_date": "2026-11-28T12:00:00+00:00", "created_date": "2026-11-28T12:00:00+00:00"},
        {"label": "CLI: Dec 10a", "status": "in_progress", "modified_date": "2026-12-10T12:00:00+00:00", "created_date": "2026-12-10T12:00:00+00:00"},
        {"label": "CLI: Dec 10b", "status": "in_progress", "modified_date": "2026-12-10T15:00:00+00:00", "created_date": "2026-12-10T15:00:00+00:00"},
    ]
    for index in range(20):
        stamp = f"2026-12-{10 + (index % 20):02d}T08:00:00+00:00" if index < 20 else "2026-09-02T08:00:00+00:00"
        items.append({"label": f"Workflow fail {index}", "status": "failed", "started_at": stamp, "completed_at": stamp})
    summary = summarize_progress_items(items, now=now)
    assert summary["counts"]["running"] == 0
    assert summary["counts"]["queued"] == 0
    assert summary["counts"]["failed"] == 0
    assert summary["counts"]["stale"] == 3
    assert summary["counts"]["older_failed"] == 20


def datetime_epoch(value: str) -> float:
    from datetime import datetime
    return datetime.fromisoformat(value).timestamp()


@pytest.mark.slow
@pytest.mark.skipif(_budget(0, 1) == 0, reason="nightly property profile only")
@hyp_settings(max_examples=12, **_HYP)
@given(injected=_injected_strategy)
def test_nightly_registry_injected_context_budget(registered_tools, injected):
    test_every_registered_tool_accepts_injected_context_without_unexpected_kwargs.__wrapped__(
        registered_tools, injected
    )
