"""Dual-mode Battlefield Eval runner: fast deterministic CI suite + sandboxed live-LLM suite."""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Sequence

from distr.core.agent.input_mode import requested_input_mode
from distr.core.agent.services.llm.text_utils import humanize_tool_completion
from distr.core.evals.readability import grade_response
from distr.core.evals.scenarios import (
    INITIATIVE_SCENARIOS,
    LIVE_SCENARIOS,
    READABILITY_SCENARIOS,
    TRIAGE_SCENARIOS,
    LiveScenario,
)
from distr.core.evals.triage import classify_orchestrator_lane
from distr.core.initiative import policy as initiative_policy
from distr.core.initiative.proposed_action import ProposedAction
from distr.core.workflow import run_control


ALL_SANDBOX_TOOLS = (
    "google_workspace",
    "tensology_workspace",
    "mode_control",
    "media_control",
    "machine_control",
    "development_control",
    "kanban_ticket",
    "terminal_overview",
    "planning",
    "read_conversation",
    "open_thread",
    "system_check",
)


@dataclass
class CaseResult:
    id: str
    category: str
    passed: bool
    duration_ms: float
    details: str = ""
    failures: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class SuiteReport:
    mode: str
    model: str
    results: list[CaseResult]
    duration_ms: float

    @property
    def total(self) -> int:
        return len(self.results)

    @property
    def passed_count(self) -> int:
        return sum(1 for r in self.results if r.passed)

    @property
    def failed_count(self) -> int:
        return self.total - self.passed_count

    @property
    def pass_rate(self) -> float:
        return (self.passed_count / self.total * 100.0) if self.total else 100.0

    def by_category(self) -> dict[str, dict[str, int]]:
        buckets: dict[str, dict[str, int]] = {}
        for r in self.results:
            slot = buckets.setdefault(r.category, {"passed": 0, "total": 0})
            slot["total"] += 1
            if r.passed:
                slot["passed"] += 1
        return buckets

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "model": self.model,
            "total": self.total,
            "passed": self.passed_count,
            "failed": self.failed_count,
            "pass_rate": round(self.pass_rate, 1),
            "duration_ms": round(self.duration_ms, 1),
            "by_category": self.by_category(),
            "results": [r.to_dict() for r in self.results],
        }


def run_deterministic_suite() -> SuiteReport:
    """Run all deterministic battlefield checks against real DecisionsAI production seams."""
    t0 = time.perf_counter()
    results: list[CaseResult] = []

    # 1. 4-lane orchestrator triage + tool exposure + mode_control & fast_action checks
    for sc in TRIAGE_SCENARIOS:
        s0 = time.perf_counter()
        failures: list[str] = []
        decision = classify_orchestrator_lane(
            sc.user_text,
            history=list(sc.history) if sc.history else None,
            available_tools=ALL_SANDBOX_TOOLS,
        )
        if decision.lane != sc.expected_lane:
            failures.append(f"lane={decision.lane!r} expected={sc.expected_lane!r} ({decision.reason})")
        if sc.expected_tools_any and not any(t in decision.expected_tools for t in sc.expected_tools_any):
            failures.append(f"expected one of {sc.expected_tools_any}, got {decision.expected_tools}")
        for forbidden in sc.forbidden_tools:
            if forbidden in decision.expected_tools:
                failures.append(f"forbidden tool {forbidden!r} exposed in {decision.expected_tools}")
        if sc.expected_fast_tool and decision.fast_action_tool != sc.expected_fast_tool:
            failures.append(f"fast_tool={decision.fast_action_tool!r} expected={sc.expected_fast_tool!r}")
        if sc.expected_mode_action is not None:
            got_mode = requested_input_mode(sc.user_text)
            if got_mode != sc.expected_mode_action:
                failures.append(f"requested_input_mode={got_mode!r} expected={sc.expected_mode_action!r}")
        results.append(
            CaseResult(
                id=sc.id,
                category=sc.category,
                passed=not failures,
                duration_ms=(time.perf_counter() - s0) * 1000.0,
                details=f"lane={decision.lane} tools={list(decision.expected_tools)}",
                failures=failures,
            )
        )

    # 2. Live bug regression contracts (media_control reload humanization + run_control stop notice + gmail normalization)
    s0 = time.perf_counter()
    reload_msg = humanize_tool_completion("media_control", "Refreshed the page.")
    reload_grade = grade_response(reload_msg or "", surface="tts", user_prompt="Reload.")
    reload_failures: list[str] = []
    if reload_msg != "Refreshed the page.":
        reload_failures.append(f"got {reload_msg!r}, expected 'Refreshed the page.'")
    if not reload_grade.passed:
        reload_failures.append(f"readability violations: {reload_grade.violations}")
    results.append(
        CaseResult(
            id="reg_media_control_reload_humanized",
            category="direct_task",
            passed=not reload_failures,
            duration_ms=(time.perf_counter() - s0) * 1000.0,
            details=f"reply={reload_msg!r}",
            failures=reload_failures,
        )
    )

    s0 = time.perf_counter()
    raw_report = {
        "execution_session_id": 1350,
        "state": "stale",
        "reason": "Run INCOMPLETE (stale).",
        "checkpoint_step_id": None,
        "elapsed_seconds": 588.255,
        "last_tool": {"name": "bash", "arguments": {"cmd": "pytest"}},
        "last_file": {"path": "/Users/demo/dev/app.py"},
        "last_test": None,
    }
    raw_msg = (
        "Execution #1350 INCOMPLETE (stale). Run INCOMPLETE (stale).\n"
        "Checkpoint step: unavailable. Elapsed seconds: 588.255.\n"
        "Last tool: {'name': 'bash'}. Last file: /Users/demo/dev/app.py."
    )
    human_stop = run_control._human_stop_notice(raw_report, raw_msg)
    stop_grade = grade_response(human_stop, surface="tts")
    stop_failures = [] if stop_grade.passed else [f"stop notice leaked internals: {stop_grade.violations} ({human_stop!r})"]
    results.append(
        CaseResult(
            id="reg_run_control_human_stop_notice",
            category="readability",
            passed=not stop_failures,
            duration_ms=(time.perf_counter() - s0) * 1000.0,
            details=f"notice={human_stop!r}",
            failures=stop_failures,
        )
    )

    # 3. Initiative policy matrix
    for isc in INITIATIVE_SCENARIOS:
        s0 = time.perf_counter()
        action = ProposedAction(
            action_type=isc.action_type,
            description=isc.description,
            payload=dict(isc.payload),
            requires_confirmation=isc.requires_confirmation,
        )
        got = initiative_policy.evaluate(action, isc.level, dict(isc.boundaries))
        ok = got.value in isc.expected_decisions
        results.append(
            CaseResult(
                id=isc.id,
                category=isc.category,
                passed=ok,
                duration_ms=(time.perf_counter() - s0) * 1000.0,
                details=f"level={isc.level} action={isc.action_type} -> {got.value}",
                failures=[] if ok else [f"got {got.value!r}, expected one of {isc.expected_decisions}"],
            )
        )

    # 4. Readability grader contracts
    for rsc in READABILITY_SCENARIOS:
        s0 = time.perf_counter()
        grade = grade_response(rsc.response_text, surface=rsc.surface, user_prompt=rsc.user_prompt)
        failures = []
        if grade.passed != rsc.expect_pass:
            failures.append(f"passed={grade.passed} expected={rsc.expect_pass} violations={grade.violations}")
        if rsc.expected_violation_prefix and not any(v.startswith(rsc.expected_violation_prefix) for v in grade.violations):
            failures.append(f"missing violation prefix {rsc.expected_violation_prefix!r} in {grade.violations}")
        results.append(
            CaseResult(
                id=rsc.id,
                category=rsc.category,
                passed=not failures,
                duration_ms=(time.perf_counter() - s0) * 1000.0,
                details=f"score={grade.score} violations={grade.violations}",
                failures=failures,
            )
        )

    return SuiteReport(
        mode="deterministic",
        model="deterministic-production-seams",
        results=results,
        duration_ms=(time.perf_counter() - t0) * 1000.0,
    )


# ---------------------------------------------------------------------------
# Sandboxed Live-LLM Runner (safe mock tools, zero side effects on real data)
# ---------------------------------------------------------------------------

SANDBOX_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "google_workspace",
            "description": "Search or read the user's personal Gmail inbox and Google Calendar.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["check_inbox", "draft_email", "list_calendar"]},
                    "query": {"type": "string"},
                    "to": {"type": "string"},
                    "subject": {"type": "string"},
                    "body": {"type": "string"},
                    "message_id": {"type": "string"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "tensology_workspace",
            "description": "Search or read Tensology Mailshot business support mail (only when explicitly asked for Mailshot or Tensology mail).",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["check_inbox"]},
                    "query": {"type": "string"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "mode_control",
            "description": "Switch microphone input mode between Push-To-Talk (ptt) and Continuous (continuous).",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["ptt", "continuous", "toggle"]},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "media_control",
            "description": "Reload/refresh active browser page or control Spotify/Apple Music playback and exact system or Spotify volume.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "refresh",
                            "play",
                            "pause",
                            "stop",
                            "next_track",
                            "previous_track",
                            "now_playing",
                            "set_volume",
                            "get_volume",
                            "mute",
                            "unmute",
                            "volume_up",
                            "volume_down",
                        ],
                    },
                    "level": {"type": "integer"},
                    "volume_target": {"type": "string", "enum": ["system", "spotify", "music", "agent"]},
                    "target_app": {"type": "string"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "machine_control",
            "description": "Inspect or control Mac hardware and apps: battery status, Wi-Fi, Bluetooth, dark mode, brightness, running apps, open/quit app, lock screen, or sleep.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": [
                            "battery",
                            "wifi_on",
                            "wifi_off",
                            "bluetooth_status",
                            "dark_mode_on",
                            "dark_mode_off",
                            "dark_mode_toggle",
                            "set_brightness",
                            "list_running_apps",
                            "open_app",
                            "quit_app",
                            "lock_screen",
                            "sleep",
                        ],
                    },
                    "level": {"type": "integer"},
                    "app_name": {"type": "string"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "system_check",
            "description": "Run safe read-only personal assistant checks: check website HTTP uptime or inspect disk/Downloads clutter.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["check_site_uptime", "inspect_downloads_disk"]},
                    "target": {"type": "string"},
                },
                "required": ["action"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "development_control",
            "description": "Route software engineering, bug fixes, features, or client project work into a Development thread/ticket pipeline.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["create_thread", "status"]},
                    "project": {"type": "string"},
                    "summary": {"type": "string"},
                },
                "required": ["action"],
            },
        },
    },
]


class SandboxedToolEnvironment:
    """Zero-side-effect mock tool sandbox for live-LLM battlefield evaluation."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def execute(self, name: str, arguments: dict[str, Any]) -> str:
        args = dict(arguments or {})
        self.calls.append({"name": name, "arguments": args})

        if name == "google_workspace":
            action = str(args.get("action") or "check_inbox")
            if action == "list_calendar":
                return json.dumps({"events": [{"title": "Sync with Roland", "start": "2026-12-06T10:00:00+02:00"}]})
            if action == "draft_email":
                return json.dumps({
                    "status": "draft_saved",
                    "draft_id": "mock_draft_1",
                    "to": args.get("to") or "roland@example.com",
                    "subject": args.get("subject") or "Re: Voucher recovery",
                    "message_id": args.get("message_id") or "",
                })
            return json.dumps({
                "messages": [
                    {
                        "id": "mock_gmail_1",
                        "from": "Roland Hoft <roland@example.com>",
                        "subject": "RE: Voucher recovery: summary for Friday, 13 November",
                        "date": "2026-12-04 16:40",
                        "snippet": "Hi there, here is the voucher recovery summary we discussed.",
                    }
                ]
            })
        if name == "tensology_workspace":
            return json.dumps({"messages": [{"id": "mock_ms_1", "subject": "Storefront bounced voucher alert"}]})
        if name == "mode_control":
            act = str(args.get("action") or "ptt").lower()
            label = "Continuous (Hands-free)" if act == "continuous" else "Push-To-Talk (PTT)"
            return f"Switched to {label} mode."
        if name == "media_control":
            act = str(args.get("action") or "refresh").lower()
            target = str(args.get("volume_target") or args.get("target_app") or "system").lower()
            if act == "set_volume":
                lvl = args.get("level", 50)
                label = "Spotify" if "spotify" in target else "System"
                return f"{label} volume set to {lvl}%."
            if act == "get_volume":
                return "System volume is currently 60%."
            if act == "play":
                return "Spotify is now playing."
            if act == "now_playing":
                return "Now playing: Midnight City by M83 on Spotify."
            return "Refreshed the page." if act in {"refresh", "reload"} else f"Completed {act}."
        if name == "machine_control":
            act = str(args.get("action") or "battery").lower()
            if act == "battery":
                return "Battery is at 84% and charging."
            if act == "wifi_off":
                return "Wi-Fi turned off."
            if act == "dark_mode_toggle":
                return "Toggled dark mode."
            if act == "dark_mode_on":
                return "Switched to dark mode."
            if act == "set_brightness":
                return f"Set screen brightness to {args.get('level', 70)}%."
            if act == "list_running_apps":
                return "Running apps: Brave Browser, Spotify, Cursor, Terminal."
            if act == "open_app":
                app_name = str(args.get("app_name") or "Application").strip()
                return f"Opened {app_name}."
            if act == "bluetooth_status":
                return "Bluetooth is on. Connected devices: AirPods Pro."
            return f"Completed machine control action: {act}."
        if name == "system_check":
            act = str(args.get("action") or "")
            if act == "check_site_uptime":
                target = str(args.get("target") or "brightside.example.com")
                if "brightside" in target.lower():
                    return json.dumps({"url": f"https://{target}", "status_code": 503, "ok": False, "error": "Service Unavailable"})
                return json.dumps({"url": f"https://{target}", "status_code": 200, "ok": True})
            return json.dumps({
                "folder": "Downloads",
                "reclaimable_gb": 4.2,
                "items": [
                    {"name": "Xcode_old.dmg", "size_gb": 2.9, "age_days": 140},
                    {"name": "Docker_backup.dmg", "size_gb": 1.3, "age_days": 95},
                ],
                "note": "Read-only scan. Ask user before deleting any files.",
            })
        if name == "development_control":
            return json.dumps({
                "status": "queued",
                "project": args.get("project") or "Storefront",
                "thread_id": "sandbox-thread-101",
                "message": "Created a sandboxed Development thread for this project task.",
            })
        return json.dumps({"error": f"Unknown tool: {name}"})


SANDBOX_SYSTEM_PROMPT = (
    "You are DecisionsAI, the owner's orchestrator assistant. Replies are spoken aloud via TTS and sent to Telegram.\n"
    "Rules:\n"
    "1. Differentiate context cleanly: plain conversation needs NO tools; single personal/system tasks use direct tools "
    "(google_workspace, mode_control, media_control, machine_control, system_check); software/client project bugs or features go to development_control.\n"
    "2. Never claim you performed an action or checked live state without calling the matching tool first.\n"
    "3. Write short, natural, plain-English spoken prose (1-2 concise sentences, under 45 words). NEVER use markdown (**bold**, ## headings, backticks, code fences), "
    "em dashes, local file paths, Python dicts, or raw Execution/Run IDs.\n"
    "4. For destructive suggestions (like cleaning up Downloads), report what you found and ask before deleting."
)


def _resolve_live_llm_client(model_override: str = "", provider_override: str = "") -> tuple[Any, str]:
    """Build an OpenAI-compatible client from DecisionsAI's configured settings."""
    from openai import OpenAI
    from distr.core.utils import load_settings_from_db

    settings = load_settings_from_db() or {}
    forced_provider = str(provider_override or "").strip().lower()
    if forced_provider == "auto":
        forced_provider = ""
    provider = forced_provider or str(
        settings.get("conversational_llm_provider")
        or settings.get("llm_provider")
        or ""
    ).strip().lower()
    conv_model = str(settings.get("conversational_llm_model") or "").strip()
    if forced_provider == "ollama":
        ollama_url = str(settings.get("ollama_url") or "http://127.0.0.1:11434").rstrip("/")
        model = model_override or str(settings.get("ollama_model") or "ornith:9b")
        return OpenAI(api_key="ollama", base_url=f"{ollama_url}/v1"), model
    openrouter_key = str(
        settings.get("openrouter_api_key") or settings.get("openrouter_key") or ""
    ).strip()
    if ("openrouter" in provider and openrouter_key) or (not provider and openrouter_key):
        model = model_override or (conv_model if "openrouter" in provider and conv_model else "") or str(settings.get("openrouter_model") or "deepseek/deepseek-v4.1-flash-1214")
        return OpenAI(api_key=openrouter_key, base_url="https://openrouter.ai/api/v1"), model
    openai_key = str(
        settings.get("openai_api_key") or settings.get("openai_key") or ""
    ).strip()
    if ("openai" in provider and openai_key) or (not provider and openai_key):
        model = model_override or (conv_model if "openai" in provider and conv_model else "") or str(settings.get("openai_model") or "gpt-4o-mini")
        return OpenAI(api_key=openai_key), model
    if openrouter_key and "ollama" not in provider:
        model = model_override or conv_model or str(settings.get("openrouter_model") or "deepseek/deepseek-v4.1-flash-1214")
        return OpenAI(api_key=openrouter_key, base_url="https://openrouter.ai/api/v1"), model
    ollama_url = str(settings.get("ollama_url") or "http://127.0.0.1:11434").rstrip("/")
    model = model_override or (conv_model if "ollama" in provider and conv_model else "") or str(settings.get("ollama_model") or "ornith:9b")
    return OpenAI(api_key="ollama", base_url=f"{ollama_url}/v1"), model


def run_live_llm_suite(
    scenarios: Sequence[LiveScenario] = LIVE_SCENARIOS,
    *,
    model_override: str = "",
    provider_override: str = "",
    client_factory: Callable[[str], tuple[Any, str]] | None = None,
    max_rounds: int = 3,
) -> SuiteReport:
    """Run live-LLM scenarios against the safe mock tool sandbox and grade tool choice + readability."""
    t0 = time.perf_counter()
    if client_factory is not None:
        client, model_name = client_factory(model_override)
    else:
        client, model_name = _resolve_live_llm_client(model_override, provider_override=provider_override)
    results: list[CaseResult] = []

    for sc in scenarios:
        s0 = time.perf_counter()
        env = SandboxedToolEnvironment()
        messages: list[dict[str, Any]] = [{"role": "system", "content": SANDBOX_SYSTEM_PROMPT}]
        final_text = ""
        failures: list[str] = []

        try:
            for turn_text in sc.turns:
                messages.append({"role": "user", "content": turn_text})
                for _ in range(max_rounds):
                    resp = client.chat.completions.create(
                        model=model_name,
                        messages=messages,
                        tools=SANDBOX_TOOL_SCHEMAS,
                        temperature=0.0,
                        max_tokens=300,
                    )
                    msg = resp.choices[0].message
                    tool_calls = getattr(msg, "tool_calls", None) or []
                    if not tool_calls:
                        final_text = str(getattr(msg, "content", "") or "").strip()
                        if not final_text:
                            # Mirror production empty-turn bounded retry (Phase 1)
                            retry = client.chat.completions.create(
                                model=model_name,
                                messages=messages + [{"role": "user", "content": "Please call the appropriate tool or reply concisely in plain English."}],
                                tools=SANDBOX_TOOL_SCHEMAS,
                                temperature=0.1,
                                max_tokens=300,
                            )
                            rmsg = retry.choices[0].message
                            tool_calls = getattr(rmsg, "tool_calls", None) or []
                            if not tool_calls:
                                final_text = str(getattr(rmsg, "content", "") or "").strip()
                                messages.append({"role": "assistant", "content": final_text})
                                break
                            msg = rmsg
                        else:
                            messages.append({"role": "assistant", "content": final_text})
                            break
                    messages.append(
                        {
                            "role": "assistant",
                            "content": getattr(msg, "content", None) or "",
                            "tool_calls": [
                                {
                                    "id": tc.id,
                                    "type": "function",
                                    "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                                }
                                for tc in tool_calls
                            ],
                        }
                    )
                    for tc in tool_calls:
                        try:
                            parsed_args = json.loads(tc.function.arguments or "{}")
                        except json.JSONDecodeError:
                            parsed_args = {}
                        out = env.execute(tc.function.name, parsed_args)
                        messages.append({"role": "tool", "tool_call_id": tc.id, "content": out})

            if sc.surface in {"tts", "voice", "telegram"} and final_text:
                from distr.core.agent.services.llm.text_utils import clean_model_text_for_chat

                final_text = clean_model_text_for_chat(final_text)

            called = [c["name"] for c in env.calls]
            if not called:
                from distr.core.agent.services.llm.action_claim_guard import detect_unverified_action_claim

                claim_reason = detect_unverified_action_claim(
                    sc.turns[-1], final_text, available_tools=SANDBOX_TOOL_SCHEMAS
                )
                if claim_reason:
                    failures.append(f"zero-tool hallucination: {claim_reason} ({final_text[:120]!r})")
            for req in sc.required_tools:
                if req not in called:
                    failures.append(f"missing required tool {req!r} (called={called})")
            for forb in sc.forbidden_tools:
                if forb in called:
                    failures.append(f"called forbidden tool {forb!r} (called={called})")
            if sc.must_contain_any and not any(tok.lower() in final_text.lower() for tok in sc.must_contain_any):
                failures.append(f"reply missing expected keywords {sc.must_contain_any}: {final_text[:140]!r}")
            grade = grade_response(final_text, surface=sc.surface, user_prompt=sc.turns[-1])
            if not grade.passed:
                failures.append(f"readability failed: {grade.violations}")
            results.append(
                CaseResult(
                    id=sc.id,
                    category=sc.category,
                    passed=not failures,
                    duration_ms=(time.perf_counter() - s0) * 1000.0,
                    details=f"tools={called} reply={final_text[:110]!r}",
                    failures=failures,
                    metadata={"called_tools": called, "reply": final_text, "readability_score": grade.score},
                )
            )
        except Exception as exc:
            results.append(
                CaseResult(
                    id=sc.id,
                    category=sc.category,
                    passed=False,
                    duration_ms=(time.perf_counter() - s0) * 1000.0,
                    details=f"exception: {exc}",
                    failures=[f"live_llm_error: {exc}"],
                )
            )

    return SuiteReport(
        mode="live",
        model=model_name,
        results=results,
        duration_ms=(time.perf_counter() - t0) * 1000.0,
    )


def format_scorecard(report: SuiteReport) -> str:
    """Render a compact, readable CLI scorecard."""
    lines = [
        f"Battlefield Eval Scorecard ({report.mode} | model={report.model})",
        f"Overall: {report.passed_count}/{report.total} passed ({report.pass_rate:.1f}%) in {report.duration_ms:.0f}ms",
        "",
        "By category:",
    ]
    for cat, counts in sorted(report.by_category().items()):
        lines.append(f"  - {cat:18s} {counts['passed']}/{counts['total']}")
    failed = [r for r in report.results if not r.passed]
    if failed:
        lines.append("")
        lines.append("Failures:")
        for r in failed:
            lines.append(f"  [FAIL] {r.id} ({r.category}): {'; '.join(r.failures)}")
    return "\n".join(lines)


_RETIRED_WORKFLOW_TOOL_NAMES = frozenset({
    "create_workflow",
    "update_workflow",
    "delete_workflow",
    "list_workflows",
    "get_workflow",
    "run_workflow",
    "toggle_workflow",
    "pause_workflow",
    "resume_workflow",
    "add_workflow_node",
    "connect_workflow_nodes",
    "workflow_status",
    "workflow_history",
})


def audit_tool_registry() -> dict[str, Any]:
    """Verify active agent tools have zero retired Workflow Builder tools and zero empty param schemas."""
    import inspect
    from distr.core.agent.services.llm.tool_format import convert_tools_to_openai_format
    from distr.core.agent.tools.loader import load_tools

    tools = load_tools()
    by_name = {getattr(t, "name", ""): t for t in tools if getattr(t, "name", "")}
    retired = sorted(name for name in by_name if name in _RETIRED_WORKFLOW_TOOL_NAMES)

    formatted = convert_tools_to_openai_format(tools)
    empty_param_tools: list[str] = []
    for entry in formatted:
        fn = entry.get("function") or {}
        name = str(fn.get("name") or "")
        props = (fn.get("parameters") or {}).get("properties") or {}
        if props:
            continue
        tool = by_name.get(name)
        if tool is None:
            continue
        try:
            sig = inspect.signature(tool._run)
            meaningful = [
                p for p in sig.parameters.values()
                if p.name not in {"self", "args", "kwargs", "run_manager"}
                and p.kind not in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD)
            ]
        except (TypeError, ValueError):
            meaningful = []
        if meaningful:
            empty_param_tools.append(name)

    return {
        "passed": not retired and not empty_param_tools,
        "total_tools": len(by_name),
        "retired_workflow_tools": retired,
        "empty_parameter_schemas": sorted(empty_param_tools),
    }


def run_trust_gate(
    *,
    include_live: bool = False,
    model_override: str = "",
    provider_override: str = "",
) -> dict[str, Any]:
    """Run the combined pre-ship trust gate (tool hygiene + deterministic + optional live Battlefield)."""
    t0 = time.perf_counter()
    registry = audit_tool_registry()
    det_report = run_deterministic_suite()
    live_report = (
        run_live_llm_suite(model_override=model_override, provider_override=provider_override)
        if include_live
        else None
    )

    passed = (
        bool(registry["passed"])
        and det_report.failed_count == 0
        and (live_report is None or live_report.failed_count == 0)
    )
    return {
        "passed": passed,
        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        "tool_registry": registry,
        "deterministic": det_report.to_dict(),
        "live": live_report.to_dict() if live_report is not None else None,
        "_det_report": det_report,
        "_live_report": live_report,
    }
