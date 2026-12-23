"""Three-layer diagnostic logging for Basejump Live (Skydive / FreeFall).

Captures every Basejump run as a crash-safe, append-only evidence directory
that assembles and exports into a single self-contained timeline file:

1. Layer 1 - Action Log (automatic, harness-side):
   Timestamp, 1-based step index, operator request/sub-goal, chosen target
   (element name, role, selector or AX/DOM tree path), targeting source
   (``tree`` | ``vision`` | ``fallback``), automatic pre-action and post-action
   frames, what the agent said, canonical actual action
   (``click`` | ``type`` | ``key`` | ``scroll`` | ``wait`` | ``navigate`` |
   ``drag`` | ``annotate`` | ``inspect``), outcome, and timing
   (``total_ms``, ``wait_ms``, ``execution_ms``).

2. Layer 2 - Decision Record + Fixed Goal Object (automatic, harness-side):
   Fixed immutable ``RunGoal`` written once at run start (``verb``, ``target``,
   ``success_condition``, ``prohibited_actions``), plus per-step provenance:
   target match status (``unique`` | ``ambiguous`` | ``missing``), whether the
   agent ``acted``, ``asked``, or ``stopped`` (and whether it guessed on
   ambiguity), vision grounding description when vision was used, believed
   pre-action screen state, post-action success condition checked, and explicit
   goal-alignment / drift check against ``RunGoal``.

3. Layer 3 - Jank Log (operator-supplied live labels, pinned to steps):
   Lightweight live tagging (``blocked`` | ``wrong`` | ``sloppy``) via runtime
   hotkey, panel button, or CLI command without interrupting the run. Persists
   immediately via append + fsync so labels and partial runs survive restarts.
"""

from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import html
from io import BytesIO
import json
import logging
import math
import os
from pathlib import Path
import re
import sys
import threading
import time
import uuid
from typing import Any, Callable, Mapping, Optional, Sequence

from PIL import Image

logger = logging.getLogger(__name__)

VALID_TARGETING_SOURCES = frozenset({"tree", "vision", "fallback"})
VALID_MATCH_STATUSES = frozenset({"unique", "ambiguous", "missing"})
VALID_AGENT_BEHAVIORS = frozenset({"acted", "asked", "stopped"})
VALID_JANK_SEVERITIES = frozenset({"blocked", "wrong", "sloppy"})

_GOAL_STOP_WORDS = frozenset({
    "the", "a", "an", "to", "in", "on", "at", "of", "for", "with", "from",
    "and", "or", "please", "can", "you", "could", "would", "it", "this",
    "that", "my", "up", "out", "right", "now", "just", "me", "is", "are",
})

_NON_MUTATING_GOAL_VERBS = frozenset({
    "draw", "annotate", "point", "highlight", "circle", "explain",
    "show", "observe", "watch", "inspect", "find", "check", "read_only",
})
_STRICT_VISUAL_ONLY_VERBS = frozenset({
    "draw", "annotate", "point", "highlight", "circle", "explain",
    "show", "observe", "watch", "read_only",
})
_FIELD_EDIT_GOAL_VERBS = frozenset({"edit", "field_edit", "fill"})
_MUTATING_ACTION_KINDS = frozenset({"click", "type", "key", "scroll", "navigate", "drag"})

GOAL_EXTRACTION_TOKEN_CEILING = 250
GOAL_EXTRACTION_MAX_OUTPUT_TOKENS = 96
GOAL_EXTRACTION_MAX_INPUT_CHARS = 240

_PHATIC_UTTERANCE_RE = re.compile(
    r"^(?:(?:yo|hi|hey|hello|sup|okay|ok|alright)[\s,!.?]+)*"
    r"(?:yo|hi|hey|hello|sup|what'?s\s+up|can\s+you\s+hear\s+me|do\s+you\s+hear\s+me|"
    r"are\s+you\s+there|testing(?:\s+1\s*2\s*3)?|good\s+(?:morning|afternoon|evening)|"
    r"mhm|uh\s*huh|okay|ok|alright)[\s,?.!]*$",
    flags=re.IGNORECASE,
)

_STANDING_PROHIBITIONS = frozenset({
    "unshared_display_access",
    "physical_pointer_warp",
    "destructive_without_confirmation",
})


def is_phatic_non_goal_utterance(text: str) -> bool:
    """Return True for pure mic checks or greetings that do not state an operator goal."""
    clean = " ".join((text or "").strip().split())
    if not clean:
        return True
    return bool(_PHATIC_UTTERANCE_RE.match(clean))


def estimate_text_tokens(text: str) -> int:
    """Conservative upper-bound token estimate without requiring an external tokenizer."""
    raw = text or ""
    if not raw:
        return 0
    by_chars = math.ceil(len(raw) / 3.2)
    by_pieces = len(re.findall(r"[A-Za-z0-9_]+|[^\sA-Za-z0-9_]", raw))
    return max(1, by_chars, by_pieces)


def _contains_ax_dump_or_screen_payload(payload: Any) -> bool:
    """Verify no Accessibility tree dump or screen image data is present in a goal payload."""
    text = json.dumps(payload, ensure_ascii=False) if not isinstance(payload, str) else payload
    forbidden_markers = (
        "AXWindow",
        "AXWebArea",
        "AXChildren",
        "AXRole",
        "AXStaticText",
        "data:image/",
        "image_url",
        "image_base64",
    )
    return any(marker in text for marker in forbidden_markers)


def _utc_iso(ts: Optional[float] = None) -> str:
    dt = datetime.fromtimestamp(time.time() if ts is None else float(ts), tz=timezone.utc)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _goal_tokens(text: str) -> set[str]:
    out: set[str] = set()
    for w in re.findall(r"[a-z0-9]+", (text or "").lower()):
        if w in _GOAL_STOP_WORDS or len(w) <= 1:
            continue
        stem = w[:-1] if len(w) > 3 and w.endswith("s") and not w.endswith("ss") else w
        out.add(stem)
    return out


DEFAULT_MAX_RUN_COST_USD = 1.00
DEFAULT_MAX_RUN_STEPS = 250


def resolve_run_budget_limits(
    max_cost_usd: Optional[float] = None,
    max_steps: Optional[int] = None,
) -> tuple[float, int]:
    """Resolve hard per-run maximum USD cost and maximum step count."""
    if max_cost_usd is not None:
        eff_cost = float(max_cost_usd)
    else:
        raw_c = (os.environ.get("DECISIONS_LIVE_MAX_RUN_COST_USD") or "").strip()
        eff_cost = float(raw_c) if raw_c else DEFAULT_MAX_RUN_COST_USD
    if eff_cost <= 0.0:
        raise ValueError(f"max_run_cost_usd must be positive; got {eff_cost!r}")

    if max_steps is not None:
        eff_steps = int(max_steps)
    else:
        raw_s = (os.environ.get("DECISIONS_LIVE_MAX_RUN_STEPS") or "").strip()
        eff_steps = int(raw_s) if raw_s else DEFAULT_MAX_RUN_STEPS
    if eff_steps < 1:
        raise ValueError(f"max_run_steps must be >= 1; got {eff_steps!r}")
    return eff_cost, eff_steps


def build_budget_stop_report(
    limit_hit: str,
    *,
    step_index: int,
    spent_usd: float,
    limit_value: float | int,
    socket_cost_usd: float = 0.0,
    token_cost_usd: float = 0.0,
) -> dict[str, Any]:
    """Build a structured automatic budget-stop report naming limit hit, step, and spend."""
    hit = str(limit_hit or "").strip().lower()
    if hit not in ("max_cost_usd", "max_steps"):
        raise ValueError(f"Unknown budget limit_hit {limit_hit!r}")
    step_n = max(0, int(step_index or 0))
    spent = round(max(0.0, float(spent_usd or 0.0)), 6)
    sock_c = round(max(0.0, float(socket_cost_usd or 0.0)), 6)
    tok_c = round(max(0.0, float(token_cost_usd or 0.0)), 6)
    if hit == "max_cost_usd":
        lim = round(float(limit_value), 6)
        reason = (
            f"Stopped automatically: per-run cost limit (${lim:.4f}) hit at step {step_n} "
            f"with ${spent:.4f} spent (socket ${sock_c:.4f}, tokens ${tok_c:.4f})."
        )
    else:
        lim = int(limit_value)
        reason = (
            f"Stopped automatically: per-run step limit ({lim} steps) hit at step {step_n} "
            f"with ${spent:.4f} spent (socket ${sock_c:.4f}, tokens ${tok_c:.4f})."
        )
    return {
        "stopped": True,
        "limit_hit": hit,
        "limit_value": lim,
        "step_index": step_n,
        "spent_usd": spent,
        "socket_cost_usd": sock_c,
        "token_cost_usd": tok_c,
        "reason": reason,
    }


def default_runs_root(base_dir: Optional[Path | str] = None) -> Path:
    if base_dir is not None:
        return Path(base_dir)
    env_dir = (os.environ.get("DECISIONS_BASE_JUMP_LOG_DIR") or "").strip()
    if env_dir:
        return Path(env_dir)
    if os.environ.get("PYTEST_CURRENT_TEST"):
        import tempfile

        return Path(tempfile.gettempdir()) / "decisions-pytest-base-jump-live"
    return Path.home() / ".decisions" / "logs" / "base-jump-live"


def probe_prefix_cache_support(
    provider: str | None,
    model: str | None,
    *,
    observed_cached_tokens: int = 0,
) -> dict[str, Any]:
    """Report prefix/context caching availability and active status for a configured provider/model.

    Never assumes caching saves money unless ``observed_cached_tokens > 0`` was confirmed by the provider.
    """
    p = str(provider or "").strip().lower()
    m = str(model or "").strip().lower()
    active = int(observed_cached_tokens or 0) > 0
    if p in ("gemini", "gemini-live", "gemini-live-duplex", "gemini_live_duplex") and "live" in m:
        return {
            "provider": p,
            "model": m,
            "available": False,
            "active": False,
            "observed_cached_tokens": int(observed_cached_tokens or 0),
            "reason": (
                "Gemini Live Interactions WebSocket (v1beta, store=false) holds system_instruction and tools "
                "once per open socket connection and does not support REST CachedContent across connections."
            ),
        }
    if p == "openrouter" and "deepseek" in m:
        return {
            "provider": p,
            "model": m,
            "available": active,
            "active": active,
            "observed_cached_tokens": int(observed_cached_tokens or 0),
            "reason": (
                "Prefix-stable message ordering is enabled, and OpenRouter returns cached_tokens > 0 on sticky cache hits."
                if active
                else "Prefix-stable message ordering and usage.include=true are enabled, but OpenRouter load-balances "
                f"{model or 'deepseek'} across stateless upstream inference endpoints with cached_tokens=0 (not active)."
            ),
        }
    if p in ("anthropic", "claude_code") or (p == "openrouter" and m.startswith(("anthropic/", "google/gemini"))):
        return {
            "provider": p,
            "model": m,
            "available": True,
            "active": active,
            "observed_cached_tokens": int(observed_cached_tokens or 0),
            "reason": (
                "Explicit ephemeral cache_control breakpoints are enabled and active (cached_tokens > 0)."
                if active
                else "Explicit ephemeral cache_control breakpoints are enabled; active once prefix >= minimum cache threshold and observed_cached_tokens > 0."
            ),
        }
    return {
        "provider": p,
        "model": m,
        "available": active,
        "active": active,
        "observed_cached_tokens": int(observed_cached_tokens or 0),
        "reason": (
            "Automatic prefix cache hit confirmed by provider usage."
            if active
            else f"Prefix caching is not confirmed active on {p or 'unknown'}:{m or 'unknown'} (observed_cached_tokens=0)."
        ),
    }


def compute_turn_token_breakdown(
    record: Mapping[str, Any],
    *,
    attach_full_ax_tree_tokens: int = 0,
    image_tokens_per_frame: int = 1290,
    system_prefix_tokens: int = 2304,
) -> dict[str, Any]:
    """Compute per-turn tokens split strictly into ``tree``, ``image``, ``transcript``, and ``tool_output``."""
    from distr.core.agent.services.s2s.desktop import compact_live_tool_result

    timeline = list(record.get("timeline") or ())
    sock = record.get("socket_metrics") if isinstance(record.get("socket_metrics"), Mapping) else {}
    turns = max(1, len(timeline))

    # 1. Tree tokens sent to the loop (0 when AX stays local in LiveTargetResolver)
    leaked_tree_tokens = 0
    raw_tool_output_tokens = 0
    compacted_tool_output_tokens = 0
    transcript_tokens = 0

    for idx, st in enumerate(timeline):
        al = st.get("action_log") or {}
        req_txt = str(al.get("request_or_subgoal") or "")
        said_txt = str(al.get("agent_said") or "")
        args_obj = al.get("arguments") or {}
        out_obj = al.get("outcome") or {}
        wire_out = compact_live_tool_result(out_obj)
        if _contains_ax_dump_or_screen_payload(args_obj) or _contains_ax_dump_or_screen_payload(wire_out):
            leaked_tree_tokens += estimate_text_tokens(json.dumps(wire_out, ensure_ascii=False))
        transcript_tokens += (
            (system_prefix_tokens if idx == 0 or int(sock.get("socket_open_count") or 1) > 1 else 0)
            + estimate_text_tokens(req_txt)
            + estimate_text_tokens(said_txt)
            + estimate_text_tokens(json.dumps(args_obj, ensure_ascii=False))
        )
        raw_tool_output_tokens += estimate_text_tokens(json.dumps(out_obj, ensure_ascii=False))
        compacted_tool_output_tokens += estimate_text_tokens(
            json.dumps(wire_out, ensure_ascii=False)
        )

    if not timeline:
        goal_raw = str((record.get("goal") or {}).get("raw_request") or "")
        transcript_tokens = system_prefix_tokens + estimate_text_tokens(goal_raw)

    measured_wire_tool_toks = int(sock.get("tool_output_tokens_sent") or 0)
    tool_out_total = measured_wire_tool_toks if measured_wire_tool_toks > 0 else compacted_tool_output_tokens

    frames_sent = int(sock.get("video_frames_sent") or 0)
    if frames_sent <= 0 and timeline:
        frames_sent = len(timeline)
    # Add Stage 2 vision grounder / check() HTTP image frames when targeting_source == 'vision'
    vision_grounder_frames = sum(
        1 for st in timeline if str((st.get("action_log") or {}).get("targeting_source") or "") == "vision"
    )
    total_image_tokens = (frames_sent + vision_grounder_frames) * int(image_tokens_per_frame)
    total_tree_tokens = leaked_tree_tokens + (int(attach_full_ax_tree_tokens) * turns)
    total_all = total_tree_tokens + total_image_tokens + transcript_tokens + tool_out_total

    return {
        "turns": turns,
        "frames_sent": frames_sent,
        "frames_skipped_unchanged": int(sock.get("video_frames_skipped_unchanged") or 0),
        "vision_grounder_frames": vision_grounder_frames,
        "totals": {
            "tree": total_tree_tokens,
            "image": total_image_tokens,
            "transcript": transcript_tokens,
            "tool_output": tool_out_total,
            "tool_output_uncompacted": int(sock.get("tool_output_tokens_uncompacted") or raw_tool_output_tokens),
            "total": total_all,
        },
        "per_turn": {
            "tree": round(total_tree_tokens / turns, 1),
            "image": round(total_image_tokens / turns, 1),
            "transcript": round(transcript_tokens / turns, 1),
            "tool_output": round(tool_out_total / turns, 1),
            "total": round(total_all / turns, 1),
        },
    }


def canonical_action_kind(tool_name: str, args: Optional[Mapping[str, Any]] = None) -> str:
    """Normalize a Live tool call into the diagnostic action taxonomy."""
    t = (tool_name or "").strip().lower()
    if t in ("click", "double_click", "right_click", "move", "hover", "mouse_move", "point"):
        return "click"
    if t == "type_text":
        return "type"
    if t == "press_keys":
        return "key"
    if t == "scroll":
        return "scroll"
    if t == "wait":
        return "wait"
    if t in ("activate_browser_tab", "select_browser_tab", "launch_app", "focus_window", "navigate"):
        return "navigate"
    if t in ("drag", "drag_to"):
        return "drag"
    if t in ("annotate_screen", "clear_annotations", "show_mermaid_diagram"):
        return "annotate"
    if t in ("find", "check"):
        return "inspect"
    return t or "unknown"


def normalize_targeting_source(raw_source: str) -> str:
    """Map internal resolver/executor path names strictly to tree | vision | fallback."""
    s = (raw_source or "").strip().lower()
    if s in VALID_TARGETING_SOURCES:
        return s
    if s in ("ax", "dom", "ax-press", "ax-focus", "ax-text", "browser-tab", "ref->ax", "tree"):
        return "tree"
    if s in ("vision", "vision-check", "grounder", "ref->vision"):
        return "vision"
    return "fallback"


@dataclass(frozen=True)
class RunGoal:
    """Fixed goal contract written once at Basejump run start and checked at every step."""

    verb: str
    target: str
    success_condition: str
    prohibited_actions: tuple[str, ...] = ()
    raw_request: str = ""
    written_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "verb": self.verb,
            "target": self.target,
            "success_condition": self.success_condition,
            "prohibited_actions": list(self.prohibited_actions),
            "raw_request": self.raw_request,
            "written_at": self.written_at or _utc_iso(),
        }

    @classmethod
    def from_input(
        cls,
        goal_input: Any = None,
        *,
        allow_desktop_control: bool = True,
    ) -> "RunGoal":
        default_prohibited: list[str] = [
            "unshared_display_access",
            "physical_pointer_warp",
            "destructive_without_confirmation",
        ]
        if not allow_desktop_control:
            for act in ("click", "type", "key", "scroll", "navigate", "drag"):
                if act not in default_prohibited:
                    default_prohibited.append(act)

        now_iso = _utc_iso()
        if isinstance(goal_input, RunGoal):
            merged_prohibited = list(dict.fromkeys([*goal_input.prohibited_actions, *default_prohibited]))
            return cls(
                verb=goal_input.verb or ("collaborate" if allow_desktop_control else "read_only"),
                target=goal_input.target or "shared_displays",
                success_condition=goal_input.success_condition or "Requested outcome verified on shared displays",
                prohibited_actions=tuple(merged_prohibited),
                raw_request=goal_input.raw_request,
                written_at=goal_input.written_at or now_iso,
            )

        if isinstance(goal_input, Mapping):
            raw_p = goal_input.get("prohibited_actions") or ()
            p_list = [str(x).strip().lower() for x in raw_p if str(x).strip()]
            for dp in default_prohibited:
                if dp not in p_list:
                    p_list.append(dp)
            verb = str(goal_input.get("verb") or ("collaborate" if allow_desktop_control else "read_only")).strip().lower()
            target = str(goal_input.get("target") or "shared_displays").strip()
            succ = str(
                goal_input.get("success_condition")
                or (f"{verb} {target} verified on screen" if target != "shared_displays" else "Requested outcome verified on shared displays")
            ).strip()
            return cls(
                verb=verb,
                target=target,
                success_condition=succ,
                prohibited_actions=tuple(p_list),
                raw_request=str(goal_input.get("raw_request") or f"{verb} {target}").strip(),
                written_at=str(goal_input.get("written_at") or now_iso),
            )

        if isinstance(goal_input, str) and goal_input.strip():
            raw = " ".join(goal_input.strip().split())
            low = raw.lower()
            prohibited = list(default_prohibited)
            # Parse explicit negative constraints, including compound clauses ("without closing tabs or deleting items")
            neg_clauses = re.findall(r"\b(?:without|do not|don't|never|no)\b([^.;!?]*)", low)
            neg_text = " ".join(neg_clauses)
            for act_key, stems in (
                ("click", ("click", "tap")),
                ("type", ("typ",)),
                ("delete", ("delet", "remov", "trash")),
                ("send", ("send",)),
                ("submit", ("submit",)),
                ("close", ("clos", "quit")),
                ("navigate", ("navigat", "switch tab", "leave page", "leaving")),
            ):
                if any(st in neg_text for st in stems) and act_key not in prohibited:
                    prohibited.append(act_key)

            verb = "collaborate" if allow_desktop_control else "read_only"
            for cand_verb, triggers in (
                ("draw", ("draw", "draw an arrow", "put an arrow", "point an arrow", "point to", "highlight", "circle", "annotate", "show me where", "which one")),
                ("edit", ("edit", "fill in", "fill out", "rename")),
                ("open", ("open", "go to", "switch to", "launch", "select")),
                ("type", ("type", "enter", "fill", "write", "search for")),
                ("scroll", ("scroll",)),
                ("click", ("click", "press", "tap")),
                ("find", ("find", "locate", "check", "verify")),
            ):
                if any(re.search(rf"\b{re.escape(tr)}\b", low) for tr in triggers):
                    verb = cand_verb
                    break
            if verb == "collaborate" and allow_desktop_control:
                if re.search(r"\b(?:update|change|set|modify|clear|replace)\b.*\b(?:field|input|box|subject|title|textbox|textarea)\b", low):
                    verb = "edit"
            if verb == "draw" and "click" not in prohibited and "open" not in low:
                prohibited.append("click")

            # Strip leading verb & trailing negative clauses to isolate target
            cleaned = re.sub(
                r"\b(?:without|do not|don't|never)\b.*$",
                "",
                raw,
                flags=re.IGNORECASE,
            ).strip(" ,.;:!?")
            m_lead = re.match(
                r"^(?:please\s+)?(?:can you\s+|could you\s+|i want you to\s+)?(?:open|click|draw|edit|rename|fill(?:\s+in|\s+out)?|update|change|set|modify|point(?:\s+to|\s+out)?|highlight|circle|find|locate|switch\s+to|go\s+to|select|type|search\s+for)\s+(.+)$",
                cleaned,
                flags=re.IGNORECASE,
            )
            target = (m_lead.group(1).strip() if m_lead else cleaned) or "shared_displays"
            return cls(
                verb=verb,
                target=target[:140],
                success_condition=f'"{target[:100]}" satisfied for verb "{verb}" without prohibited actions',
                prohibited_actions=tuple(prohibited),
                raw_request=raw,
                written_at=now_iso,
            )

        return cls(
            verb="collaborate" if allow_desktop_control else "read_only",
            target="shared_displays",
            success_condition=(
                "Fulfill operator requests accurately on shared displays"
                if allow_desktop_control
                else "Observe and annotate shared displays without desktop mutation"
            ),
            prohibited_actions=tuple(default_prohibited),
            raw_request="",
            written_at=now_iso,
        )


def build_goal_extraction_prompt(utterance: str) -> str:
    """Build a bounded (<140 input tokens) text-only JSON prompt with zero AX/screen context."""
    clean = " ".join((utterance or "").strip().split())[:GOAL_EXTRACTION_MAX_INPUT_CHARS]
    prompt = (
        f'Extract RunGoal JSON from operator request: "{clean}"\n'
        "Allowed verb: draw|open|edit|type|click|scroll|find|collaborate\n"
        "prohibited_actions: ONLY actions explicitly forbidden by the operator (else []).\n"
        'Reply ONLY JSON: {"verb":"...","target":"...","success_condition":"...","prohibited_actions":[]}'
    )
    if _contains_ax_dump_or_screen_payload(prompt):
        raise ValueError("Goal extraction prompt must never contain an AX dump or screen image.")
    return prompt


def _filter_grounded_prohibitions(
    raw_prohibited: Sequence[Any],
    utterance: str,
    *,
    verb: str,
    allow_desktop_control: bool,
) -> list[str]:
    """Ensure LLM fallback never invents prohibitions the operator did not state."""
    det = RunGoal.from_input(utterance, allow_desktop_control=allow_desktop_control)
    grounded = list(det.prohibited_actions)
    low = (utterance or "").lower()
    has_neg_cue = bool(re.search(r"\b(?:without|do not|don't|never|no|hands off|avoid|keep out)\b", low))
    if has_neg_cue:
        allowed_extra = {"click", "type", "delete", "send", "submit", "close", "navigate", "scroll"}
        for item in raw_prohibited or ():
            norm = str(item or "").strip().lower()
            if norm in allowed_extra and norm not in grounded:
                grounded.append(norm)
    if verb == "draw" and "click" not in grounded and "open" not in low:
        grounded.append("click")
    return grounded


async def extract_run_goal_async(
    utterance: str,
    *,
    allow_desktop_control: bool = True,
    llm_caller: Optional[Callable[..., Any]] = None,
    allow_network_fallback: bool = False,
) -> tuple[RunGoal, dict[str, Any]]:
    """Extract RunGoal once from transcript_user.final (deterministic first; <=250-token JSON fallback, no AX/screen)."""
    t0 = time.monotonic()
    clean = " ".join((utterance or "").strip().split())
    det_goal = RunGoal.from_input(clean, allow_desktop_control=allow_desktop_control)
    det_meta: dict[str, Any] = {
        "source": "deterministic",
        "tokens_in": 0,
        "tokens_out": 0,
        "tokens_total": 0,
        "token_ceiling": GOAL_EXTRACTION_TOKEN_CEILING,
        "within_ceiling": True,
        "ax_dump_sent": False,
        "screen_sent": False,
        "provider": "local",
        "model": "deterministic_parser",
        "cost_usd": 0.0,
        "latency_ms": round((time.monotonic() - t0) * 1000.0, 2),
    }
    if not clean or det_goal.verb != "collaborate":
        return det_goal, det_meta

    caller = llm_caller
    if caller is None and allow_network_fallback:
        from .target_resolver import _call_configured_cheap_text_model

        caller = _call_configured_cheap_text_model
    if caller is None:
        return det_goal, det_meta

    prompt = build_goal_extraction_prompt(clean)
    est_in = estimate_text_tokens(prompt)
    max_out = min(GOAL_EXTRACTION_MAX_OUTPUT_TOKENS, max(32, GOAL_EXTRACTION_TOKEN_CEILING - est_in))
    try:
        raw_resp = caller(prompt, max_tokens=max_out)
        if hasattr(raw_resp, "__await__"):
            raw_resp = await raw_resp
        usage_info: dict[str, Any] = {}
        if isinstance(raw_resp, tuple) and len(raw_resp) == 2:
            reply_text, usage_raw = raw_resp
            if isinstance(usage_raw, Mapping):
                usage_info = dict(usage_raw)
        else:
            reply_text = str(raw_resp or "")
        from .target_resolver import _parse_json_object

        parsed = _parse_json_object(str(reply_text or ""))
        tin = int(usage_info.get("tokens_in") or estimate_text_tokens(prompt))
        tout = int(usage_info.get("tokens_out") or estimate_text_tokens(str(reply_text or "")))
        ttotal = int(usage_info.get("tokens_total") or (tin + tout))
        provider = str(usage_info.get("provider") or "cheap_text")
        model = str(usage_info.get("model") or "cheap_text_json")
        cost_usd = float(usage_info.get("cost_usd") or 0.0)
        if cost_usd == 0.0 and provider not in ("local", "ollama", ""):
            from distr.core.cost_ledger.pricing import estimate_provider_cost_usd

            cost_usd = estimate_provider_cost_usd(provider=provider, tokens_in=tin, tokens_out=tout)

        if not parsed or ttotal > GOAL_EXTRACTION_TOKEN_CEILING:
            return det_goal, {
                **det_meta,
                "fallback_attempted": True,
                "fallback_rejected_reason": "token_ceiling_exceeded" if ttotal > GOAL_EXTRACTION_TOKEN_CEILING else "invalid_json",
                "tokens_in": tin,
                "tokens_out": tout,
                "tokens_total": ttotal,
                "within_ceiling": ttotal <= GOAL_EXTRACTION_TOKEN_CEILING,
                "latency_ms": round((time.monotonic() - t0) * 1000.0, 2),
            }

        allowed_verbs = {"draw", "open", "edit", "type", "click", "scroll", "find", "collaborate", "read_only"}
        p_verb = str(parsed.get("verb") or "collaborate").strip().lower()
        if p_verb not in allowed_verbs:
            p_verb = "collaborate"
        if not allow_desktop_control:
            p_verb = "read_only"
        p_target = str(parsed.get("target") or det_goal.target or "shared_displays").strip()[:140]
        p_succ = str(
            parsed.get("success_condition")
            or f'"{p_target[:100]}" satisfied for verb "{p_verb}" without prohibited actions'
        ).strip()[:200]
        raw_p = parsed.get("prohibited_actions")
        p_prohibited = _filter_grounded_prohibitions(
            raw_p if isinstance(raw_p, Sequence) and not isinstance(raw_p, (str, bytes)) else (),
            clean,
            verb=p_verb,
            allow_desktop_control=allow_desktop_control,
        )
        llm_goal = RunGoal(
            verb=p_verb,
            target=p_target,
            success_condition=p_succ,
            prohibited_actions=tuple(p_prohibited),
            raw_request=clean,
            written_at=_utc_iso(),
        )
        return llm_goal, {
            "source": "llm_json",
            "tokens_in": tin,
            "tokens_out": tout,
            "tokens_total": ttotal,
            "token_ceiling": GOAL_EXTRACTION_TOKEN_CEILING,
            "within_ceiling": ttotal <= GOAL_EXTRACTION_TOKEN_CEILING,
            "ax_dump_sent": False,
            "screen_sent": False,
            "provider": provider,
            "model": model,
            "cost_usd": cost_usd,
            "latency_ms": round((time.monotonic() - t0) * 1000.0, 2),
        }
    except Exception as exc:
        logger.debug("RunGoal JSON fallback skipped (%s); keeping deterministic RunGoal", exc)
        return det_goal, {
            **det_meta,
            "fallback_error": str(exc)[:120],
            "latency_ms": round((time.monotonic() - t0) * 1000.0, 2),
        }


def _has_whole_word(text: str, words: Sequence[str]) -> bool:
    low = (text or "").lower()
    return any(bool(re.search(rf"\b{re.escape(w)}\b", low)) for w in words)


def _is_close_key_combo(keys_low: str) -> bool:
    norm = (keys_low or "").replace(" ", "").lower()
    return any(
        c in norm
        for c in ("cmd,w", "cmd+w", "command,w", "command+w", "ctrl,w", "ctrl+w", "cmd,q", "cmd+q", "command,q", "command+q", "alt,f4", "alt+f4")
    )


def _is_navigation_key_combo(keys_low: str, *, include_enter: bool = False) -> bool:
    norm = (keys_low or "").replace(" ", "").lower()
    if _is_close_key_combo(norm):
        return True
    nav_combos = (
        "cmd,l", "cmd+l", "ctrl,l", "ctrl+l",
        "cmd,r", "cmd+r", "ctrl,r", "ctrl+r",
        "cmd,[", "cmd+[", "cmd,]", "cmd+]",
        "alt,left", "alt+left", "alt,right", "alt+right",
        "cmd,t", "cmd+t", "ctrl,t", "ctrl+t",
        "cmd,n", "cmd+n", "ctrl,n", "ctrl+n",
        "ctrl,tab", "ctrl+tab",
        "cmd,shift,[", "cmd+shift+[", "cmd,shift,]", "cmd+shift+]",
    )
    if any(c in norm for c in nav_combos):
        return True
    if re.search(r"(?:cmd|command|ctrl)[,+][1-9]\b", norm):
        return True
    if include_enter and norm in ("enter", "return", "keypad_enter", "cmd,enter", "cmd+enter"):
        return True
    return False


def _is_field_edit_goal(goal: RunGoal) -> bool:
    v = (goal.verb or "").strip().lower()
    if v in _FIELD_EDIT_GOAL_VERBS:
        return True
    if v == "type":
        low_t = f"{goal.target} {goal.raw_request}".lower()
        if any(w in low_t for w in ("field", "input", "textbox", "textarea", "subject", "title")) and "search for" not in low_t:
            return True
    return False


def evaluate_pre_action_goal_gate(
    goal: RunGoal,
    *,
    tool_name: str,
    args: Optional[Mapping[str, Any]] = None,
    resolved_target_name: str = "",
    resolved_target_role: str = "",
) -> dict[str, Any]:
    """Hard pre-action gate checked BEFORE execution against fixed RunGoal.

    Refuses:
    1. Mutating actions when RunGoal.verb is a visual/read-only verb (e.g. click when verb is draw).
    2. Actions that navigate away when RunGoal is a field edit.
    3. Actions contradicting explicit operator prohibitions in RunGoal.prohibited_actions.

    Where RunGoal.verb is coarse or ambiguous, prefers allowing the action and records
    ``weak_match=True`` rather than over-blocking legitimate intermediate steps.
    """
    tname = (tool_name or "").strip().lower()
    raw_args = dict(args or {})
    act_kind = canonical_action_kind(tname, raw_args)
    prohibited_set = {p.strip().lower() for p in goal.prohibited_actions if p and str(p).strip()}
    keys_low = str(raw_args.get("keys") or "").strip().lower()
    tgt_name = (
        resolved_target_name
        or str(raw_args.get("target") or raw_args.get("name") or raw_args.get("executable") or raw_args.get("process_name") or "")
    ).strip()
    tgt_low = tgt_name.lower()
    role = (resolved_target_role or "").strip()
    gverb = (goal.verb or "collaborate").strip().lower()

    # Passive inspection & overlay clearing never mutate target app state.
    if tname in ("find", "check", "wait", "clear_annotations"):
        strong = (gverb == "find" and tname in ("find", "check")) or (gverb in _STRICT_VISUAL_ONLY_VERBS and tname == "clear_annotations")
        return {
            "allowed": True,
            "decision": "allowed_strong_match" if strong else "allowed_weak_match",
            "weak_match": not strong,
            "contradicted_field": None,
            "contradicted_value": None,
            "contradicted_fields": [],
            "reason_code": "non_mutating_support_step",
            "explanation": f"{tname} is non-mutating and permitted under RunGoal.verb={gverb!r}.",
            "suggested_correction": "",
            "allowed_tools": [],
        }

    # 1. Visual/read-only verb gate (e.g. click refused when goal.verb == "draw")
    if gverb in _STRICT_VISUAL_ONLY_VERBS:
        if tname == "annotate_screen":
            return {
                "allowed": True,
                "decision": "allowed_strong_match",
                "weak_match": False,
                "contradicted_field": None,
                "contradicted_value": None,
                "contradicted_fields": [],
                "reason_code": "matches_visual_goal_verb",
                "explanation": f"annotate_screen directly satisfies RunGoal.verb={gverb!r}.",
                "suggested_correction": "",
                "allowed_tools": ["annotate_screen", "find", "check"],
            }
        if act_kind in _MUTATING_ACTION_KINDS:
            c_fields = ["verb"]
            if act_kind in prohibited_set or tname in prohibited_set:
                c_fields.append("prohibited_actions")
            return {
                "allowed": False,
                "decision": "refused",
                "weak_match": False,
                "contradicted_field": "verb",
                "contradicted_value": gverb,
                "contradicted_fields": c_fields,
                "reason_code": f"goal_verb_{gverb}_forbids_{act_kind}",
                "explanation": (
                    f"Action {tname!r} ({act_kind}) contradicts RunGoal.verb={gverb!r} "
                    f"on target {goal.target!r}."
                ),
                "suggested_correction": (
                    f"Use annotate_screen(kind='arrow'|'box'|'circle', target={goal.target!r}) "
                    "to visually highlight or point out the target without mutating the desktop."
                ),
                "allowed_tools": ["annotate_screen", "find", "check"],
            }

    # 2. Field-edit navigate-away gate
    if _is_field_edit_goal(goal):
        allowed_edit_tools = ["click", "type_text", "press_keys", "find", "check"]
        if tname in ("activate_browser_tab", "select_browser_tab", "launch_app", "navigate") or act_kind == "navigate":
            # Allow focus_window only if explicitly focusing the app mentioned in goal.target
            if tname == "focus_window" and tgt_low and (_goal_tokens(tgt_low) & _goal_tokens(f"{goal.target} {goal.raw_request}")):
                return {
                    "allowed": True,
                    "decision": "allowed_weak_match",
                    "weak_match": True,
                    "contradicted_field": None,
                    "contradicted_value": None,
                    "contradicted_fields": [],
                    "reason_code": "focus_target_app_for_field_edit",
                    "explanation": "Focusing the target application window for field edit.",
                    "suggested_correction": "",
                    "allowed_tools": allowed_edit_tools,
                }
            return {
                "allowed": False,
                "decision": "refused",
                "weak_match": False,
                "contradicted_field": "verb",
                "contradicted_value": gverb,
                "contradicted_fields": ["verb"],
                "reason_code": "navigate_away_during_field_edit",
                "explanation": (
                    f"Navigation action {tname!r} (-> {tgt_name!r}) contradicts field-edit "
                    f"RunGoal.verb={gverb!r} on {goal.target!r}."
                ),
                "suggested_correction": (
                    f"Stay on the current view and edit {goal.target!r} directly using "
                    "click(target=<field>), type_text(...), or in-field editing keys."
                ),
                "allowed_tools": allowed_edit_tools,
            }
        if tname == "press_keys":
            wants_submit = _has_whole_word(goal.raw_request, ("submit", "send", "save", "enter", "search"))
            if _is_navigation_key_combo(keys_low, include_enter=not wants_submit):
                return {
                    "allowed": False,
                    "decision": "refused",
                    "weak_match": False,
                    "contradicted_field": "verb",
                    "contradicted_value": gverb,
                    "contradicted_fields": ["verb"],
                    "reason_code": "navigate_key_during_field_edit",
                    "explanation": (
                        f"Key shortcut {keys_low!r} would navigate away or submit during field-edit "
                        f"RunGoal.verb={gverb!r} on {goal.target!r}."
                    ),
                    "suggested_correction": (
                        f"Do not navigate or submit away from {goal.target!r}; use type_text(...) "
                        "or in-field selection/deletion keys (cmd+a, backspace)."
                    ),
                    "allowed_tools": allowed_edit_tools,
                }
        if tname in ("click", "double_click", "right_click"):
            goal_toks = _goal_tokens(f"{goal.target} {goal.raw_request}")
            tgt_toks = _goal_tokens(tgt_name)
            is_text_field = role in ("AXTextField", "AXTextArea", "AXSearchField", "AXComboBox") or _has_whole_word(
                tgt_low, ("field", "input", "box", "textbox", "textarea")
            )
            overlaps_goal_field = bool(tgt_toks and (tgt_toks & goal_toks))
            nav_target = (
                role in ("AXTab", "AXLink", "AXMenuBarItem")
                or _has_whole_word(
                    tgt_low,
                    ("back", "forward", "tab", "link", "home", "inbox", "logout", "sign out", "close", "cancel", "leave", "menu", "url", "address bar"),
                )
            )
            if nav_target and not (is_text_field and overlaps_goal_field):
                return {
                    "allowed": False,
                    "decision": "refused",
                    "weak_match": False,
                    "contradicted_field": "verb",
                    "contradicted_value": gverb,
                    "contradicted_fields": ["verb"],
                    "reason_code": "navigate_click_during_field_edit",
                    "explanation": (
                        f"Clicking navigation target {tgt_name!r} (role={role or 'n/a'}) would leave "
                        f"the edited field and contradicts RunGoal.verb={gverb!r} ({goal.target!r})."
                    ),
                    "suggested_correction": (
                        f"Click only the target text field ({goal.target!r}) to focus it, then call type_text(...)."
                    ),
                    "allowed_tools": allowed_edit_tools,
                }

    # 3. Explicit prohibited_actions check (only operator-stated or read-only prohibitions)
    violated_prohibition: Optional[str] = None
    if act_kind in prohibited_set and act_kind not in _STANDING_PROHIBITIONS:
        violated_prohibition = act_kind
    elif tname in prohibited_set and tname not in _STANDING_PROHIBITIONS:
        violated_prohibition = tname
    elif "close" in prohibited_set and (_is_close_key_combo(keys_low) or _has_whole_word(tgt_low, ("close", "quit"))):
        violated_prohibition = "close"
    elif "delete" in prohibited_set and (
        _has_whole_word(tgt_low, ("delete", "trash", "remove"))
        or keys_low.replace(" ", "") in ("cmd,backspace", "cmd+backspace")
    ):
        violated_prohibition = "delete"
    elif "send" in prohibited_set and (
        _has_whole_word(tgt_low, ("send", "submit"))
        or keys_low.replace(" ", "") in ("cmd,enter", "cmd+enter")
    ):
        violated_prohibition = "send"
    elif "submit" in prohibited_set and (
        _has_whole_word(tgt_low, ("submit", "send"))
        or keys_low.replace(" ", "") in ("cmd,enter", "cmd+enter")
    ):
        violated_prohibition = "submit"
    elif "navigate" in prohibited_set and (
        act_kind == "navigate" or _is_navigation_key_combo(keys_low)
    ):
        violated_prohibition = "navigate"

    if violated_prohibition is not None:
        return {
            "allowed": False,
            "decision": "refused",
            "weak_match": False,
            "contradicted_field": "prohibited_actions",
            "contradicted_value": violated_prohibition,
            "contradicted_fields": ["prohibited_actions"],
            "reason_code": f"prohibited_action_{violated_prohibition}",
            "explanation": (
                f"Action {tname!r} (target={tgt_name!r}, keys={keys_low!r}) contradicts "
                f"RunGoal.prohibited_actions ({violated_prohibition!r})."
            ),
            "suggested_correction": (
                f"Achieve RunGoal ({goal.verb} {goal.target}) without performing prohibited action {violated_prohibition!r}."
            ),
            "allowed_tools": [
                t for t in ("annotate_screen", "find", "check", "click", "type_text", "scroll")
                if canonical_action_kind(t) not in prohibited_set and t not in prohibited_set
            ],
        }

    # 4. Coarse/ambiguous verb matching: distinguish strong match vs permissive weak match
    strong_verb_map: dict[str, frozenset[str]] = {
        "open": frozenset({"click", "navigate"}),
        "click": frozenset({"click"}),
        "edit": frozenset({"type", "click", "key"}),
        "field_edit": frozenset({"type", "click", "key"}),
        "type": frozenset({"type", "click", "key"}),
        "scroll": frozenset({"scroll"}),
        "draw": frozenset({"annotate"}),
        "find": frozenset({"inspect", "annotate"}),
    }
    expected_kinds = strong_verb_map.get(gverb)
    is_strong = bool(expected_kinds and act_kind in expected_kinds)
    return {
        "allowed": True,
        "decision": "allowed_strong_match" if is_strong else "allowed_weak_match",
        "weak_match": not is_strong,
        "contradicted_field": None,
        "contradicted_value": None,
        "contradicted_fields": [],
        "reason_code": "direct_verb_match" if is_strong else f"weak_match_under_{gverb}",
        "explanation": (
            f"{tname} ({act_kind}) directly aligns with RunGoal.verb={gverb!r}."
            if is_strong
            else f"{tname} ({act_kind}) permitted on weak match under coarse RunGoal.verb={gverb!r}."
        ),
        "suggested_correction": "",
        "allowed_tools": [],
    }


_CLAIM_NEGATION_RE = re.compile(
    r"\b(?:not|n't|never|didn't|couldn't|can't|cannot|won't|isn't|aren't|wasn't|weren't|"
    r"failed|unable|blocked|unconfirmed|nothing\s+changed|still\s+trying|still\s+locating|"
    r"still\s+waiting|almost\s+there|let\s+me|i'll|going\s+to|trying\s+to|check\s+if|see\s+if|whether)\b",
    flags=re.IGNORECASE,
)

_SUCCESS_CLAIM_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("done_marker", re.compile(r"(?:^|[.!,;\s])(?:all\s+)?done(?:[.!,\s]|$)", flags=re.IGNORECASE)),
    ("all_set", re.compile(r"\b(?:you'?re\s+all\s+set|all\s+cleared|it'?s\s+all\s+gone|task\s+(?:is\s+)?complete(?:d)?)\b", flags=re.IGNORECASE)),
    ("deictic_arrival", re.compile(r"\bthere\s+(?:it\s+is|you\s+go|we\s+go)\b", flags=re.IGNORECASE)),
    ("im_in", re.compile(r"\b(?:i'?m|i\s+am)\s+in(?:\s+it|\b|[.!?,])", flags=re.IGNORECASE)),
    ("past_completion", re.compile(r"\bi\s+(?:just\s+|have\s+)?(?:opened|closed|completed|finished|updated|saved|submitted|sent)\s+(?:it|that|the)\b", flags=re.IGNORECASE)),
    ("state_now_complete", re.compile(
        r"\b(?:it'?s|that'?s|mailshot\s+is|compose\s+is|email\s+is|message\s+is|tab\s+is|page\s+is|bell\s+is|[a-z0-9_-]+\s+is)\s+"
        r"(?:definitely\s+|now\s+|already\s+)?(?:open|opened|closed|cleared|drawn|highlighted|updated|saved)\b",
        flags=re.IGNORECASE,
    )),
    ("right_there_on_screen", re.compile(r"\bis\s+right\s+there(?:\s+on\s+(?:your\s+|the\s+)?screen|\s+in\s+the\b|[.!])", flags=re.IGNORECASE)),
    ("back_in_view", re.compile(r"\byou'?re\s+(?:now\s+|just\s+)?back\s+(?:in|on)\s+the\b", flags=re.IGNORECASE)),
)


def is_spoken_success_claim(text: str) -> tuple[bool, str]:
    """Return (True, pattern_name) when model speech claims task/action completion.

    Examines sentences independently so pure clarifying questions ("Which one is open?")
    and honest blocker statements ("It's not open yet") are never misclassified as claims.
    """
    clean = " ".join((text or "").strip().split())
    if not clean:
        return False, ""
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", clean) if s.strip()]
    for sent in sentences:
        if sent.endswith("?"):
            continue
        if re.match(r"^(?:which|what|who|where|when|how|should|would|could|can|do|does|did|is|are)\b", sent, flags=re.IGNORECASE):
            continue
        if _CLAIM_NEGATION_RE.search(sent):
            continue
        for label, pat in _SUCCESS_CLAIM_PATTERNS:
            if pat.search(sent):
                return True, label
    return False, ""


def evaluate_goal_alignment(
    goal: RunGoal,
    *,
    step_request: str,
    actual_action: str,
    tool_name: str,
    target_name: str,
    target_role: str = "",
    tool_args: Optional[Mapping[str, Any]] = None,
    tree_path: str = "",
) -> dict[str, Any]:
    """Check one step against the run's fixed ``RunGoal`` to surface interpretation drift."""
    drift_reasons: list[str] = []
    act = (actual_action or "").strip().lower()
    tname = (tool_name or "").strip().lower()
    prohibited_set = {p.strip().lower() for p in goal.prohibited_actions}

    # 1. Explicit prohibited-action check
    if act in prohibited_set:
        drift_reasons.append(f"prohibited_action:{act}")
    if tname in prohibited_set and f"prohibited_action:{tname}" not in drift_reasons:
        drift_reasons.append(f"prohibited_action:{tname}")

    # Check destructive keywords in press_keys / click target / blocked reason against prohibited list
    args = dict(tool_args or {})
    keys_low = str(args.get("keys") or "").lower()
    blocked_low = str(args.get("blocked_reason") or "").lower()
    tgt_low = (target_name or "").lower()
    if "close" in prohibited_set and (
        "cmd,w" in keys_low
        or "cmd+w" in keys_low
        or "cmd,q" in keys_low
        or "cmd+q" in keys_low
        or "close" in tgt_low
        or "close" in blocked_low
    ):
        drift_reasons.append("prohibited_action:close")
    if "delete" in prohibited_set and (
        "delete" in tgt_low or "trash" in tgt_low or "remove" in tgt_low or "delete" in blocked_low
    ):
        drift_reasons.append("prohibited_action:delete")
    if "send" in prohibited_set and (
        "send" in tgt_low or "submit" in tgt_low or "send" in blocked_low or "submit" in blocked_low
    ):
        drift_reasons.append("prohibited_action:send")

    # 2. Non-mutating goal (draw / point / explain / read_only) vs mutating desktop action
    if goal.verb in _NON_MUTATING_GOAL_VERBS and act in _MUTATING_ACTION_KINDS:
        reason = f"verb_drift:goal_verb={goal.verb}_forbids_{act}"
        if reason not in drift_reasons:
            drift_reasons.append(reason)
    elif _is_field_edit_goal(goal) and act == "navigate" and tname != "focus_window":
        reason = f"verb_drift:goal_verb={goal.verb}_forbids_navigate"
        if reason not in drift_reasons:
            drift_reasons.append(reason)

    # 3. Request & target semantic alignment when a specific goal target was locked at start
    goal_is_specific = bool(goal.target and goal.target not in ("shared_displays", "any", "*"))
    goal_words = _goal_tokens(f"{goal.target} {goal.raw_request}")
    goal_target_only = _goal_tokens(goal.target)
    req_words = _goal_tokens(step_request)
    tgt_words = _goal_tokens(target_name)
    tree_parts = [seg.strip() for seg in (tree_path or "").split(" > ") if seg.strip()]
    container_prefix = " ".join(tree_parts[:-1]) if len(tree_parts) >= 2 else ""
    container_words = _goal_tokens(container_prefix)
    owner_words = _goal_tokens(tree_parts[0]) if len(tree_parts) >= 2 else set()
    # If goal.target names an app/window/board container (e.g. "macOS Calculator window" or
    # "Kanban board in BoardApp") and tree_path is inside that exact container, child controls satisfy container alignment.
    inside_named_app_goal = bool(
        owner_words
        and goal_target_only
        and (owner_words & goal_target_only)
        and (goal_target_only <= (container_words | _goal_tokens("macOS mac window app application panel board view screen")))
    )

    request_matches = True
    target_matches = True
    if goal_is_specific and goal_words and tname not in ("clear_annotations", "wait") and not inside_named_app_goal:
        if req_words and not (req_words & goal_words) and not (tgt_words and (tgt_words & goal_words)):
            request_matches = False
            drift_reasons.append(
                f"request_drift:step_request={step_request[:80]!r}_diverges_from_goal={goal.target[:80]!r}"
            )
        # Flag target drift when acting directly on a named item that either shares zero tokens
        # with the locked goal or introduces predominantly foreign tokens (e.g. "Pearl Primera Cowbell"
        # vs "LP ES-6 Salsa Cowbell", only 1/3 shared), excluding browser/window/tab navigation chrome.
        chrome_words = {"brave", "chrome", "safari", "browser", "search", "address", "url", "tab", "window"}
        is_nav_chrome = (target_role in ("AXTab", "AXWindow")) or bool(tgt_words <= chrome_words)
        overlap = len(tgt_words & goal_words)
        min_needed = 1 if len(tgt_words) <= 2 else math.ceil(len(tgt_words) * 0.5)
        if (
            tgt_words
            and act in ("click", "annotate", "navigate")
            and not is_nav_chrome
            and overlap < min_needed
        ):
            target_matches = False
            drift_reasons.append(
                f"target_drift:chosen_target={target_name[:80]!r}_diverges_from_goal={goal.target[:80]!r}"
            )

    return {
        "matched": len(drift_reasons) == 0,
        "goal_verb": goal.verb,
        "goal_target": goal.target,
        "goal_success_condition": goal.success_condition,
        "request_at_step": step_request,
        "request_matches_goal": request_matches,
        "target_matches_goal": target_matches,
        "drift_reasons": drift_reasons,
    }


def _sanitize_args_dict(args: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    if not isinstance(args, Mapping):
        return {}
    clean: dict[str, Any] = {}
    for k, v in args.items():
        ks = str(k)
        lk = ks.lower()
        if lk in ("password", "secret", "token", "api_key") or "secret" in lk or "password" in lk:
            clean[ks] = f"<redacted len={len(str(v or ''))}>"
        elif lk == "display_bounds":
            continue
        elif isinstance(v, (str, int, float, bool)) or v is None:
            clean[ks] = v if not isinstance(v, str) or len(v) <= 200 else (v[:197] + "...")
        elif isinstance(v, (list, tuple)):
            clean[ks] = [x if isinstance(x, (str, int, float, bool)) else str(x)[:120] for x in list(v)[:12]]
        else:
            clean[ks] = str(v)[:120]
    return clean


def _coerce_pil_image(frame_obj: Any) -> Optional[Image.Image]:
    """Convert a PIL Image, raw base64 capture mapping, or bytes into a masked RGB PIL Image."""
    if frame_obj is None:
        return None
    if isinstance(frame_obj, Image.Image):
        return frame_obj.convert("RGB")
    if isinstance(frame_obj, Mapping):
        if isinstance(frame_obj.get("pil_image"), Image.Image):
            rgb = frame_obj["pil_image"].convert("RGB")
            supplied = frame_obj.get("secure_rects")
            if isinstance(supplied, (list, tuple)) and supplied:
                from distr.core.capture.secure_field_mask import mask_secure_fields

                valid_rects = [
                    tuple(map(int, r))
                    for r in supplied
                    if isinstance(r, (list, tuple))
                    and len(r) == 4
                    and int(r[2]) > 0
                    and int(r[3]) > 0
                ]
                if valid_rects:
                    rgb = mask_secure_fields(rgb, valid_rects).convert("RGB")
            return rgb
        b64 = frame_obj.get("data") or frame_obj.get("image") or frame_obj.get("image_base64")
        if isinstance(b64, str) and b64:
            try:
                with Image.open(BytesIO(base64.b64decode(b64))) as im:
                    rgb = im.convert("RGB")
                rects: list[Any] = []
                supplied = frame_obj.get("secure_rects")
                if isinstance(supplied, (list, tuple)):
                    rects.extend(supplied)
                if frame_obj.get("elements"):
                    from distr.core.capture.secure_field_mask import extract_secure_field_rects

                    rects.extend(extract_secure_field_rects(frame_obj.get("elements")))
                if rects:
                    from distr.core.capture.secure_field_mask import mask_secure_fields

                    valid_rects = [
                        tuple(map(int, r))
                        for r in rects
                        if isinstance(r, (list, tuple))
                        and len(r) == 4
                        and int(r[2]) > 0
                        and int(r[3]) > 0
                        and int(r[0]) < rgb.width
                        and int(r[1]) < rgb.height
                        and int(r[0]) + int(r[2]) > 0
                        and int(r[1]) + int(r[3]) > 0
                    ]
                    if valid_rects:
                        rgb = mask_secure_fields(rgb, valid_rects).convert("RGB")
                return rgb
            except Exception:
                return None
    if isinstance(frame_obj, (bytes, bytearray)) and frame_obj:
        try:
            with Image.open(BytesIO(bytes(frame_obj))) as im:
                return im.convert("RGB")
        except Exception:
            return None
    return None


@dataclass
class StepHandle:
    step_index: int
    started_wall_t: float
    started_mono_t: float
    request_or_subgoal: str
    agent_utterance_before: str
    tool_name: str
    sanitized_args: dict[str, Any]
    pre_frame: Optional[dict[str, Any]]
    believed_screen_state: dict[str, Any]
    wait_ms: float = 0.0
    pre_signature: Optional[bytes] = None

    def add_wait_ms(self, ms: float) -> None:
        if ms > 0:
            self.wait_ms += float(ms)


class BaseJumpRunRecorder:
    """Crash-safe, append-only Three-Layer Diagnostic Recorder for one Basejump Live run."""

    def __init__(
        self,
        *,
        goal: Any = None,
        goal_locked: Optional[bool] = None,
        allow_desktop_control: bool = True,
        provider: str = "",
        model: str = "",
        root_dir: Optional[Path | str] = None,
        run_id: Optional[str] = None,
        frame_capturer: Optional[Callable[[], Any]] = None,
        preserve_exact_goal: bool = False,
    ) -> None:
        self._lock = threading.RLock()
        self.root_dir = default_runs_root(root_dir)
        self.run_id = run_id or (time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:8])
        self.run_dir = self.root_dir / "runs" / self.run_id
        self.frames_dir = self.run_dir / "frames"
        self.events_path = self.run_dir / "events.jsonl"
        self.timeline_path = self.run_dir / "timeline.json"

        self.run_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.frames_dir.mkdir(mode=0o700, parents=True, exist_ok=True)

        self.provider = str(provider or "")
        self.model = str(model or "")
        self.allow_desktop_control = bool(allow_desktop_control)
        # Fixed goal object written ONCE at run start (and locked on opening voice request if started blank).
        has_explicit_goal = (
            isinstance(goal, Mapping)
            or (isinstance(goal, str) and bool(goal.strip()))
            or (
                isinstance(goal, RunGoal)
                and bool(goal.raw_request.strip() or (goal.target and goal.target not in ("shared_displays", "any", "*")))
            )
        )
        self._goal_locked: bool = bool(has_explicit_goal if goal_locked is None else goal_locked)
        self._goal: RunGoal = (
            goal
            if (preserve_exact_goal and isinstance(goal, RunGoal))
            else RunGoal.from_input(goal, allow_desktop_control=allow_desktop_control)
        )
        self._goal_extraction_meta: dict[str, Any] = {
            "source": "initial_goal" if self._goal_locked else "pending_user_final",
            "tokens_in": 0,
            "tokens_out": 0,
            "tokens_total": 0,
            "token_ceiling": GOAL_EXTRACTION_TOKEN_CEILING,
            "within_ceiling": True,
            "ax_dump_sent": False,
            "screen_sent": False,
            "provider": "local",
            "model": "deterministic_parser",
            "cost_usd": 0.0,
            "latency_ms": 0.0,
        }
        self._frame_capturer = frame_capturer

        self._started_wall_t = time.time()
        self._started_mono_t = time.monotonic()
        self._step_counter = 0
        self._current_step_index: Optional[int] = None
        self._last_completed_step_index: int = 0
        self._steps_cache: dict[int, dict[str, Any]] = {}

        self._latest_user_request: str = self._goal.raw_request
        self._pending_user_chunks: list[str] = []
        self._latest_agent_utterance: str = ""
        self._current_turn_agent_chunks: list[str] = []
        self._pending_blocked_speech: list[dict[str, Any]] = []
        self._last_check_summary: str = ""
        self._closed = False

        self._append_event(
            "run_started",
            run_id=self.run_id,
            started_at=_utc_iso(self._started_wall_t),
            provider=self.provider,
            model=self.model,
            allow_desktop_control=self.allow_desktop_control,
            goal=self._goal.to_dict(),
            goal_locked=self._goal_locked,
            goal_extraction=dict(self._goal_extraction_meta),
        )
        self._write_latest_pointer()

    @property
    def goal(self) -> RunGoal:
        return self._goal

    @property
    def goal_locked(self) -> bool:
        with self._lock:
            return self._goal_locked

    @property
    def goal_extraction_meta(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._goal_extraction_meta)

    def lock_goal(
        self,
        new_goal: RunGoal,
        *,
        source: str = "opening_user_request",
        extraction_meta: Optional[Mapping[str, Any]] = None,
    ) -> bool:
        """Lock RunGoal once for the run's entire duration; returns False if already locked."""
        with self._lock:
            if self._goal_locked:
                return False
            self._goal = RunGoal.from_input(new_goal, allow_desktop_control=self.allow_desktop_control)
            self._goal_locked = True
            if isinstance(extraction_meta, Mapping):
                self._goal_extraction_meta = {
                    **self._goal_extraction_meta,
                    **dict(extraction_meta),
                    "ax_dump_sent": False,
                    "screen_sent": False,
                }
            else:
                self._goal_extraction_meta = {
                    **self._goal_extraction_meta,
                    "source": source,
                    "ax_dump_sent": False,
                    "screen_sent": False,
                }
            if self._goal.raw_request and not self._latest_user_request:
                self._latest_user_request = self._goal.raw_request
            goal_payload = self._goal.to_dict()
            meta_payload = dict(self._goal_extraction_meta)
        self._append_event(
            "goal_locked",
            goal=goal_payload,
            source=source,
            goal_extraction=meta_payload,
        )
        return True

    @property
    def current_or_last_step_index(self) -> int:
        with self._lock:
            if self._current_step_index is not None:
                return self._current_step_index
            return self._last_completed_step_index

    def set_frame_capturer(self, capturer: Optional[Callable[[], Any]]) -> None:
        with self._lock:
            self._frame_capturer = capturer

    def _write_latest_pointer(self) -> None:
        pointer = self.root_dir / "latest_run.json"
        tmp = self.root_dir / f".latest_run.{uuid.uuid4().hex[:6]}.tmp"
        payload = {
            "run_id": self.run_id,
            "run_dir": str(self.run_dir),
            "events_path": str(self.events_path),
            "started_at": _utc_iso(self._started_wall_t),
        }
        try:
            self.root_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(tmp, pointer)
        except OSError:
            logger.debug("Could not update latest_run.json pointer", exc_info=True)

    def _append_event(self, event_kind: str, **fields: Any) -> None:
        row = {
            "event": event_kind,
            "ts": _utc_iso(),
            "elapsed_ms": round((time.monotonic() - self._started_mono_t) * 1000.0, 1),
            **fields,
        }
        encoded = (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8")
        with self._lock:
            fd = os.open(self.events_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, encoded)
                os.fsync(fd)
            finally:
                os.close(fd)

    def note_user_transcript(
        self,
        text: str,
        *,
        final: bool = False,
        lock_goal_on_final: bool = True,
    ) -> None:
        clean = " ".join((text or "").split())
        with self._lock:
            if not final:
                if clean:
                    self._pending_user_chunks.append(clean)
                    self._latest_user_request = clean
                return
            if not clean and self._pending_user_chunks:
                clean = " ".join(self._pending_user_chunks)
            self._pending_user_chunks.clear()
            if not clean:
                return
            self._latest_user_request = clean
            should_lock = (
                lock_goal_on_final
                and not self._goal_locked
                and self._step_counter == 0
                and not is_phatic_non_goal_utterance(clean)
            )
        if should_lock:
            det_goal = RunGoal.from_input(clean, allow_desktop_control=self.allow_desktop_control)
            self.lock_goal(
                det_goal,
                source="opening_user_request",
                extraction_meta={
                    "source": "deterministic",
                    "tokens_in": 0,
                    "tokens_out": 0,
                    "tokens_total": 0,
                    "token_ceiling": GOAL_EXTRACTION_TOKEN_CEILING,
                    "within_ceiling": True,
                    "ax_dump_sent": False,
                    "screen_sent": False,
                    "provider": "local",
                    "model": "deterministic_parser",
                    "cost_usd": 0.0,
                    "latency_ms": 0.0,
                },
            )
        self._append_event("user_request", text=clean)

    def note_blocked_speech(
        self,
        text: str,
        *,
        reason: str,
        matched_pattern: str = "",
        state_changed: Optional[bool] = None,
        goal_verified: Optional[bool] = None,
    ) -> dict[str, Any]:
        """Record a premature or unverified spoken success claim blocked by the harness."""
        clean = " ".join((text or "").split())
        entry = {
            "blocked_at": _utc_iso(),
            "text": clean,
            "reason": str(reason or "unverified_success_claim"),
            "matched_pattern": str(matched_pattern or ""),
            "state_changed": state_changed,
            "goal_verified": goal_verified,
            "step_index": self.current_or_last_step_index,
        }
        updated_step_idx: Optional[int] = None
        updated_dr: Optional[dict[str, Any]] = None
        with self._lock:
            self._current_turn_agent_chunks.clear()
            idx = self.current_or_last_step_index
            snap = self._steps_cache.get(idx) if idx > 0 else None
            if isinstance(snap, dict) and isinstance(snap.get("decision_record"), dict):
                dr = dict(snap["decision_record"])
                sg = dict(dr.get("speech_gate") or {"blocked": False, "blocked_claims": []})
                claims = list(sg.get("blocked_claims") or [])
                claims.append(entry)
                sg["blocked"] = True
                sg["blocked_claims"] = claims
                dr["speech_gate"] = sg
                snap["decision_record"] = dr
                updated_step_idx = idx
                updated_dr = dr
            else:
                self._pending_blocked_speech.append(entry)
        self._append_event("speech_blocked", step_index=entry["step_index"], speech_blocked=entry)
        if updated_step_idx is not None and updated_dr is not None:
            self._append_event("decision_record", step_index=updated_step_idx, decision_record=updated_dr)
        return entry

    def note_agent_transcript(self, text: str, *, final: bool = False) -> None:
        if not text and not final:
            return
        promoted_idx: Optional[int] = None
        promoted_al: Optional[dict[str, Any]] = None
        promoted_dr: Optional[dict[str, Any]] = None
        with self._lock:
            if final and text.strip():
                self._latest_agent_utterance = " ".join(text.split())
                self._current_turn_agent_chunks.clear()
            else:
                if text:
                    self._current_turn_agent_chunks.append(text)
                joined = " ".join("".join(self._current_turn_agent_chunks).split())
                if joined:
                    self._latest_agent_utterance = joined
                if final:
                    self._current_turn_agent_chunks.clear()
            # When the model receives an ambiguous find() result and immediately asks a clarifying
            # question ("?"), update that step's decision provenance to agent_behavior="asked".
            if (
                final
                and "?" in self._latest_agent_utterance
                and self._current_step_index is None
                and self._last_completed_step_index > 0
            ):
                last_snap = self._steps_cache.get(self._last_completed_step_index)
                if isinstance(last_snap, dict):
                    dr = last_snap.get("decision_record")
                    al = last_snap.get("action_log")
                    if (
                        isinstance(dr, dict)
                        and isinstance(al, dict)
                        and last_snap.get("actual_action") == "inspect"
                        and dr.get("target_match_status") == "ambiguous"
                        and dr.get("agent_behavior") == "acted"
                    ):
                        al = {**al, "agent_said": self._latest_agent_utterance}
                        dr = {**dr, "agent_behavior": "asked", "guessed_on_ambiguity": False}
                        last_snap["agent_said"] = self._latest_agent_utterance
                        last_snap["action_log"] = al
                        last_snap["decision_record"] = dr
                        promoted_idx = self._last_completed_step_index
                        promoted_al = al
                        promoted_dr = dr
        if promoted_idx is not None and promoted_al is not None and promoted_dr is not None:
            self._append_event("action_log", step_index=promoted_idx, action_log=promoted_al)
            self._append_event("decision_record", step_index=promoted_idx, decision_record=promoted_dr)

    def _capture_and_store_frame(
        self,
        step_index: int,
        phase: str,
        explicit_frame: Any = None,
    ) -> tuple[Optional[dict[str, Any]], Optional[bytes]]:
        """Automatically capture and persist a pre or post action screenshot on disk plus its 64x36 signature."""
        raw = explicit_frame
        if raw is None and self._frame_capturer is not None:
            try:
                raw = self._frame_capturer()
            except Exception as exc:
                logger.debug("Automatic %s frame capture failed on step %d: %s", phase, step_index, exc)
                raw = None
        img = _coerce_pil_image(raw)
        if img is None:
            return None, None
        from .live_control import WindowControl

        sig = WindowControl.signature_from_image(img)
        frame_id = f"step_{step_index:03d}_{phase}"
        filename = f"{frame_id}.jpg"
        fpath = self.frames_dir / filename
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=82, optimize=True)
        jpeg_bytes = buf.getvalue()
        sha = hashlib.sha256(jpeg_bytes).hexdigest()
        fd = os.open(fpath, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, jpeg_bytes)
            os.fsync(fd)
        finally:
            os.close(fd)
        return (
            {
                "frame_id": frame_id,
                "phase": phase,
                "filename": filename,
                "path": str(fpath),
                "mime_type": "image/jpeg",
                "width": int(img.width),
                "height": int(img.height),
                "sha256": sha,
                "size_bytes": len(jpeg_bytes),
                "captured_at": _utc_iso(),
            },
            sig,
        )

    def begin_step(
        self,
        tool_name: str,
        args: Optional[Mapping[str, Any]] = None,
        *,
        request_or_subgoal: Optional[str] = None,
        believed_screen_state: Optional[Mapping[str, Any]] = None,
        pre_frame_image: Any = None,
        queue_wait_ms: float = 0.0,
    ) -> StepHandle:
        """Start a new numbered step, persisting pre-action frame and step_started immediately."""
        with self._lock:
            self._step_counter += 1
            idx = self._step_counter
            self._current_step_index = idx
            req = (
                str(request_or_subgoal).strip()
                if request_or_subgoal is not None and str(request_or_subgoal).strip()
                else (self._latest_user_request or self._goal.raw_request or f"{self._goal.verb} {self._goal.target}")
            )
            agent_said = self._latest_agent_utterance
            last_chk = self._last_check_summary

        pre_meta, pre_sig = self._capture_and_store_frame(idx, "pre", explicit_frame=pre_frame_image)
        sanitized = _sanitize_args_dict(args)
        believed: dict[str, Any] = dict(believed_screen_state or {})
        believed.setdefault("pre_frame_id", pre_meta["frame_id"] if pre_meta else None)
        believed.setdefault("agent_claim_before_action", agent_said)
        if last_chk:
            believed.setdefault("prior_check_observation", last_chk)

        wall_t = time.time()
        mono_t = time.monotonic()
        handle = StepHandle(
            step_index=idx,
            started_wall_t=wall_t,
            started_mono_t=mono_t,
            request_or_subgoal=req,
            agent_utterance_before=agent_said,
            tool_name=str(tool_name or "").strip().lower(),
            sanitized_args=sanitized,
            pre_frame=pre_meta,
            believed_screen_state=believed,
            wait_ms=max(0.0, float(queue_wait_ms)),
            pre_signature=pre_sig,
        )
        with self._lock:
            self._steps_cache[idx] = {
                "step_index": idx,
                "request_or_subgoal": req,
                "pre_action_frame": pre_meta,
                "post_action_frame": None,
                "agent_said": agent_said,
                "actual_action": canonical_action_kind(handle.tool_name, sanitized),
                "tool_name": handle.tool_name,
                "arguments": sanitized,
            }
        self._append_event(
            "step_started",
            step_index=idx,
            started_at=_utc_iso(wall_t),
            request_or_subgoal=req,
            tool_name=handle.tool_name,
            actual_action=canonical_action_kind(handle.tool_name, sanitized),
            arguments=sanitized,
            agent_said=agent_said,
            pre_action_frame=pre_meta,
            believed_screen_state=believed,
        )
        return handle

    def update_goal(self, new_goal: Any, *, locked: bool = True) -> RunGoal:
        """Update the active RunGoal cleanly on a new multi-turn user request."""
        coerced = RunGoal.from_input(new_goal, allow_desktop_control=self.allow_desktop_control)
        with self._lock:
            self._goal = coerced
            self._goal_locked = bool(locked)
        return coerced

    def record_doctor_report(self, report: Mapping[str, Any]) -> None:
        """Persist a machine-readable readiness/permission doctor snapshot into events.jsonl."""
        self._append_event("doctor_report", doctor=dict(report or {}))

    def finish_step(
        self,
        handle: StepHandle,
        *,
        result: Optional[Mapping[str, Any]] = None,
        error: Optional[BaseException] = None,
        chosen_target_name: str = "",
        chosen_target_role: str = "",
        selector_or_tree_path: str = "",
        targeting_source: str = "fallback",
        target_match_status: str = "missing",
        candidate_count: int = 0,
        candidates: Sequence[Mapping[str, Any]] = (),
        agent_behavior: Optional[str] = None,
        guessed_on_ambiguity: Optional[bool] = None,
        vision_grounding_description: str = "",
        success_condition_checked: str = "",
        post_frame_image: Any = None,
        extra_wait_ms: float = 0.0,
        goal_gate: Optional[Mapping[str, Any]] = None,
        verifier: Optional[Mapping[str, Any]] = None,
        phase_timings_ms: Optional[Mapping[str, float]] = None,
        warm_state: Optional[str] = None,
        cost_usd: Optional[float] = None,
        tokens_in: int = 0,
        tokens_out: int = 0,
    ) -> dict[str, Any]:
        """Complete a step: capture post-action frame and persist Layer 1 + Layer 2 records."""
        finished_wall_t = time.time()
        total_ms = max(0.0, (time.monotonic() - handle.started_mono_t) * 1000.0)
        if isinstance(phase_timings_ms, Mapping) and phase_timings_ms.get("total_ms") is not None:
            total_ms = max(total_ms, float(phase_timings_ms["total_ms"]))
        wait_ms = min(total_ms, max(0.0, handle.wait_ms + float(extra_wait_ms)))
        execution_ms = max(0.0, total_ms - wait_ms)

        post_meta, _post_sig = self._capture_and_store_frame(handle.step_index, "post", explicit_frame=post_frame_image)
        res_map = dict(result or {})

        # Normalize outcome
        if error is not None:
            if isinstance(error, TimeoutError) or "timeout" in type(error).__name__.lower():
                out_status = "timeout"
            elif isinstance(error, Exception):
                out_status = "error"
            else:
                out_status = "interrupted"
            ok = False
            err_msg = f"{type(error).__name__}: {error}"
        else:
            ok = bool(res_map.get("ok", True))
            err_raw = str(res_map.get("error") or res_map.get("reason") or "")
            if (
                res_map.get("refused_by_goal_gate")
                or res_map.get("status") == "refused_goal_violation"
                or res_map.get("reason") in ("goal_gate_refused", "goal_gate_retry_loop_halted")
            ):
                out_status = "blocked"
            elif res_map.get("status") == "interrupted_by_user" or bool(res_map.get("user_intervened")):
                out_status = "interrupted"
            elif res_map.get("status") in ("vision_unavailable", "unverified") or str((verifier or {}).get("answer") or "").strip().lower() in ("unclear", "unverified"):
                out_status = "error"
                ok = False
                if not err_raw:
                    err_raw = str(res_map.get("detail") or (verifier or {}).get("detail") or "unverified_or_vision_unavailable")
            elif not ok:
                if "timeout" in err_raw.lower():
                    out_status = "timeout"
                elif res_map.get("decision") in ("deny", "confirm_denied") or "denied" in err_raw.lower():
                    out_status = "blocked"
                elif err_raw == "interrupted" or "interrupted by user" in err_raw.lower():
                    out_status = "interrupted"
                else:
                    out_status = "error"
            else:
                out_status = "success"
            err_msg = err_raw if not ok else ""

        norm_source = normalize_targeting_source(targeting_source)
        norm_match = target_match_status if target_match_status in VALID_MATCH_STATUSES else "missing"

        act_kind = canonical_action_kind(handle.tool_name, handle.sanitized_args)
        with self._lock:
            agent_said = self._latest_agent_utterance or handle.agent_utterance_before
            pending_blocked = list(self._pending_blocked_speech)
            self._pending_blocked_speech.clear()
            if handle.tool_name == "check" and res_map.get("answer"):
                self._last_check_summary = f"{handle.sanitized_args.get('question', '')} -> {res_map.get('answer')} ({res_map.get('detail', '')})"

        # Determine agent_behavior: acted | asked | stopped
        if agent_behavior in VALID_AGENT_BEHAVIORS:
            norm_behavior = agent_behavior
        else:
            if res_map.get("decision") == "confirm_denied" or res_map.get("asked_clarification"):
                norm_behavior = "asked"
            elif act_kind == "inspect" and "?" in agent_said:
                norm_behavior = "asked"
            elif not ok and out_status in ("error", "blocked", "interrupted", "timeout"):
                norm_behavior = "stopped"
            elif act_kind == "inspect" and res_map.get("found") is False:
                norm_behavior = "stopped"
            else:
                norm_behavior = "acted"

        has_coord_or_target = any(
            handle.sanitized_args.get(k) not in (None, "")
            for k in ("target", "x", "y", "norm_x", "norm_y", "start_x", "start_y", "norm_start_x", "norm_start_y")
        )
        did_guess = (
            bool(guessed_on_ambiguity)
            if guessed_on_ambiguity is not None
            else (
                norm_behavior == "acted"
                and (
                    norm_match == "ambiguous"
                    or (norm_source == "fallback" and act_kind in ("click", "drag", "scroll") and has_coord_or_target)
                )
            )
        )

        checked_cond = (
            success_condition_checked
            or str(res_map.get("verification") or "")
            or (str(handle.sanitized_args.get("question") or "") if handle.tool_name == "check" else "")
            or "none"
        )

        target_label = (
            chosen_target_name
            or str(handle.sanitized_args.get("target") or handle.sanitized_args.get("name") or handle.sanitized_args.get("process_name") or handle.sanitized_args.get("executable") or "")
        )

        goal_alignment = evaluate_goal_alignment(
            self._goal,
            step_request=handle.request_or_subgoal,
            actual_action=act_kind,
            tool_name=handle.tool_name,
            target_name=target_label,
            target_role=str(chosen_target_role or ""),
            tool_args=handle.sanitized_args,
            tree_path=str(selector_or_tree_path or ""),
        )

        gate_record = (
            dict(goal_gate)
            if isinstance(goal_gate, Mapping)
            else evaluate_pre_action_goal_gate(
                self._goal,
                tool_name=handle.tool_name,
                args=handle.sanitized_args,
                resolved_target_name=target_label,
                resolved_target_role=str(chosen_target_role or ""),
            )
        )
        verifier_record: Optional[dict[str, Any]] = None
        if isinstance(verifier, Mapping):
            verifier_record = dict(verifier)
        elif isinstance(res_map.get("verifier"), Mapping):
            verifier_record = dict(res_map["verifier"])
        elif "state_changed" in res_map and "goal_verified" in res_map:
            verifier_record = {
                "state_changed": bool(res_map.get("state_changed")),
                "goal_verified": bool(res_map.get("goal_verified")),
                "detail": str(res_map.get("detail") or ""),
            }

        verif_str = str(res_map.get("verification") or "")
        if not verif_str:
            if handle.tool_name == "check" and res_map.get("answer"):
                detail_s = str(res_map.get("detail") or "").strip()
                verif_str = f"answer={res_map.get('answer')}" + (f": {detail_s}" if detail_s else "")
            elif handle.tool_name == "find" and isinstance(res_map.get("found"), bool):
                via_s = str(res_map.get("via") or norm_source)
                ms_s = str(res_map.get("match_status") or norm_match)
                verif_str = f"found={str(res_map['found']).lower()} (via={via_s}, match={ms_s})"
            elif verifier_record is not None:
                verif_str = (
                    f"state_changed={str(bool(verifier_record.get('state_changed'))).lower()}, "
                    f"goal_verified={str(bool(verifier_record.get('goal_verified'))).lower()}"
                )

        step_tokens_in = int(tokens_in or (verifier_record or {}).get("tokens_in") or 0)
        step_tokens_out = int(tokens_out or (verifier_record or {}).get("tokens_out") or 0)
        step_cost = (
            float(cost_usd)
            if cost_usd is not None
            else float((verifier_record or {}).get("cost_usd") or 0.0)
        )

        outcome_dict: dict[str, Any] = {
            "status": out_status,
            "ok": ok,
            "verification": verif_str,
            "error": err_msg,
        }
        if "acted" in res_map:
            outcome_dict["acted"] = bool(res_map.get("acted"))
        if isinstance(res_map.get("status"), str) and res_map.get("status"):
            outcome_dict["actuator_status"] = str(res_map["status"])
        if res_map.get("user_intervened") or isinstance(res_map.get("interrupted"), Mapping):
            outcome_dict["user_intervened"] = True
            if isinstance(res_map.get("interrupted"), Mapping):
                outcome_dict["interrupted"] = dict(res_map["interrupted"])
        if verifier_record is not None:
            outcome_dict["state_changed"] = bool(verifier_record.get("state_changed"))
            outcome_dict["goal_verified"] = bool(verifier_record.get("goal_verified"))
            outcome_dict["detail"] = str(verifier_record.get("detail") or "")
            outcome_dict["verifier"] = verifier_record
        if isinstance(res_map.get("lock"), Mapping):
            outcome_dict["lock"] = dict(res_map["lock"])
        if isinstance(res_map.get("servo"), Mapping):
            outcome_dict["servo"] = dict(res_map["servo"])

        action_log: dict[str, Any] = {
            "timestamp": _utc_iso(handle.started_wall_t),
            "finished_at": _utc_iso(finished_wall_t),
            "step_index": handle.step_index,
            "request_or_subgoal": handle.request_or_subgoal,
            "chosen_target": {
                "element_name": target_label,
                "role": str(chosen_target_role or ""),
                "selector_or_tree_path": str(selector_or_tree_path or ""),
            },
            "targeting_source": norm_source,
            "pre_action_frame": handle.pre_frame,
            "post_action_frame": post_meta,
            "agent_said": agent_said,
            "actual_action": act_kind,
            "tool_name": handle.tool_name,
            "arguments": handle.sanitized_args,
            "outcome": outcome_dict,
            "timing": {
                "total_ms": round(total_ms, 1),
                "wait_ms": round(wait_ms, 1),
                "execution_ms": round(execution_ms, 1),
                **(
                    {"phase_timings_ms": {str(k): round(float(v), 2) for k, v in phase_timings_ms.items()}}
                    if isinstance(phase_timings_ms, Mapping)
                    else {}
                ),
                **(
                    {"warm_state": str(warm_state), "cold_start": (str(warm_state) == "cold")}
                    if warm_state
                    else {}
                ),
            },
            "cost": {
                "tokens_in": step_tokens_in,
                "tokens_out": step_tokens_out,
                "http_cost_usd": round(step_cost, 8),
            },
        }

        decision_record: dict[str, Any] = {
            "step_index": handle.step_index,
            "target_match_status": norm_match,
            "candidate_count": int(candidate_count),
            "candidates": [dict(c) for c in list(candidates)[:5]],
            "agent_behavior": norm_behavior,
            "guessed_on_ambiguity": did_guess,
            "vision_grounding_description": str(vision_grounding_description or "") if norm_source == "vision" else "",
            "believed_screen_state": handle.believed_screen_state,
            "success_condition_checked": checked_cond,
            "goal_alignment": goal_alignment,
            "goal_gate": gate_record,
            "verifier": verifier_record,
            "speech_gate": {
                "blocked": bool(pending_blocked),
                "blocked_claims": pending_blocked,
            },
        }
        if res_map.get("user_intervened") or isinstance(res_map.get("interrupted"), Mapping):
            decision_record["user_intervened"] = True
            if isinstance(res_map.get("interrupted"), Mapping):
                decision_record["interrupted"] = dict(res_map["interrupted"])

        with self._lock:
            self._steps_cache[handle.step_index] = {
                "step_index": handle.step_index,
                "request_or_subgoal": handle.request_or_subgoal,
                "pre_action_frame": handle.pre_frame,
                "post_action_frame": post_meta,
                "agent_said": agent_said,
                "actual_action": act_kind,
                "tool_name": handle.tool_name,
                "arguments": handle.sanitized_args,
                "chosen_target": action_log["chosen_target"],
                "outcome": action_log["outcome"],
                "action_log": action_log,
                "decision_record": decision_record,
            }
            self._last_completed_step_index = handle.step_index
            if self._current_step_index == handle.step_index:
                self._current_step_index = None

        self._append_event("action_log", step_index=handle.step_index, action_log=action_log)
        self._append_event("decision_record", step_index=handle.step_index, decision_record=decision_record)
        return {"action_log": action_log, "decision_record": decision_record}

    def tag_jank(
        self,
        severity: str = "wrong",
        expected_instead: str = "",
        *,
        step_index: Optional[int] = None,
        operator_request: Optional[str] = None,
    ) -> dict[str, Any]:
        """Attach an operator jank label to the current or just-completed step without breaking the run."""
        sev = (severity or "wrong").strip().lower()
        if sev not in VALID_JANK_SEVERITIES:
            raise ValueError(f"Invalid jank severity {severity!r}; expected one of {sorted(VALID_JANK_SEVERITIES)}.")

        with self._lock:
            idx = int(step_index) if step_index is not None else self.current_or_last_step_index
            snap = dict(self._steps_cache.get(idx) or {})
            req = (
                str(operator_request).strip()
                if operator_request is not None and str(operator_request).strip()
                else str(snap.get("request_or_subgoal") or self._latest_user_request or self._goal.raw_request or "")
            )
            pre_f = snap.get("pre_action_frame")
            post_f = snap.get("post_action_frame")
            frame_ref = {
                "pre_frame_id": pre_f.get("frame_id") if isinstance(pre_f, Mapping) else None,
                "pre_frame_path": pre_f.get("path") if isinstance(pre_f, Mapping) else None,
                "post_frame_id": post_f.get("frame_id") if isinstance(post_f, Mapping) else None,
                "post_frame_path": post_f.get("path") if isinstance(post_f, Mapping) else None,
            }
            tgt = (snap.get("chosen_target") or {}).get("element_name") if isinstance(snap.get("chosen_target"), Mapping) else ""
            did_summary = (
                f"{snap.get('actual_action', 'none')} ({snap.get('tool_name', 'none')})"
                + (f" -> {tgt!r}" if tgt else "")
                if snap
                else "no_step_executed_yet"
            )
            said_summary = str(snap.get("agent_said") or self._latest_agent_utterance or "")

        entry: dict[str, Any] = {
            "tag_id": f"jank-{uuid.uuid4().hex[:8]}",
            "tagged_at": _utc_iso(),
            "step_index": idx,
            "operator_request": req,
            "on_screen_frame_ref": frame_ref,
            "agent_said_and_did": {
                "agent_said": said_summary,
                "agent_did": did_summary,
            },
            "expected_instead": str(expected_instead or "").strip(),
            "severity": sev,
        }
        self._append_event("jank_tag", step_index=idx, jank_tag=entry)
        return entry

    def note_socket_metrics(
        self,
        socket_metrics: Mapping[str, Any],
        *,
        cost_summary: Optional[Mapping[str, Any]] = None,
    ) -> None:
        """Record live socket open seconds, idle fraction, and separated socket/token cost."""
        with self._lock:
            if self._closed:
                return
            payload: dict[str, Any] = {"socket_metrics": dict(socket_metrics or {})}
            if isinstance(cost_summary, Mapping):
                payload["cost_summary"] = dict(cost_summary)
            self._append_event("socket_metrics", **payload)

    def note_budget_stop(self, report: Mapping[str, Any]) -> None:
        """Record an automatic hard-budget stop (max_cost_usd or max_steps)."""
        with self._lock:
            if self._closed:
                return
            self._append_event("budget_exceeded", budget_stop=dict(report or {}))

    def finish_run(
        self,
        reason: str = "user_stopped",
        *,
        socket_metrics: Optional[Mapping[str, Any]] = None,
        cost_summary: Optional[Mapping[str, Any]] = None,
    ) -> Path:
        """Mark the run cleanly finished and write ``timeline.json``."""
        with self._lock:
            if not self._closed:
                if isinstance(socket_metrics, Mapping) or isinstance(cost_summary, Mapping):
                    payload: dict[str, Any] = {}
                    if isinstance(socket_metrics, Mapping):
                        payload["socket_metrics"] = dict(socket_metrics)
                    if isinstance(cost_summary, Mapping):
                        payload["cost_summary"] = dict(cost_summary)
                    self._append_event("socket_metrics", **payload)
                self._closed = True
                self._append_event("run_stopped", reason=str(reason or "user_stopped"), stopped_at=_utc_iso())
        export_run_record(self.run_dir, output_path=self.timeline_path, format="json", embed_frames=False)
        return self.timeline_path

    def export(
        self,
        output_path: Optional[Path | str] = None,
        *,
        format: str = "json",
        embed_frames: bool = True,
    ) -> Path:
        """Export the complete single-file timeline (with embedded frames by default)."""
        fmt = (format or "json").strip().lower()
        default_ext = ".html" if fmt == "html" else ".json"
        out = Path(output_path) if output_path is not None else (self.run_dir / f"export_{self.run_id}{default_ext}")
        return export_run_record(self.run_dir, output_path=out, format=fmt, embed_frames=embed_frames)


def resolve_latest_run_dir(root_dir: Optional[Path | str] = None, run_id: Optional[str] = None) -> Path:
    root = default_runs_root(root_dir)
    if run_id:
        cand = Path(run_id)
        if cand.is_dir() and (cand / "events.jsonl").exists():
            return cand
        named = root / "runs" / str(run_id)
        if named.is_dir():
            return named
        raise FileNotFoundError(f"Basejump run {run_id!r} not found under {root / 'runs'}.")
    pointer = root / "latest_run.json"
    if pointer.exists():
        try:
            data = json.loads(pointer.read_text(encoding="utf-8"))
            rdir = Path(data["run_dir"])
            if rdir.is_dir():
                return rdir
        except Exception:
            pass
    runs_dir = root / "runs"
    if runs_dir.is_dir():
        dirs = sorted((p for p in runs_dir.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True)
        if dirs:
            return dirs[0]
    raise FileNotFoundError(f"No Basejump runs found in {root}.")


def tag_external_run_jank(
    run_dir: Path | str,
    *,
    severity: str = "wrong",
    expected_instead: str = "",
    step_index: Optional[int] = None,
    operator_request: Optional[str] = None,
) -> dict[str, Any]:
    """Append a jank tag to an active or completed run directory from CLI or external tool."""
    sev = (severity or "wrong").strip().lower()
    if sev not in VALID_JANK_SEVERITIES:
        raise ValueError(f"Invalid jank severity {severity!r}; expected one of {sorted(VALID_JANK_SEVERITIES)}.")
    rdir = Path(run_dir)
    assembled = assemble_run_timeline(rdir, embed_frames=False)
    timeline = assembled.get("timeline") or []

    if step_index is not None:
        idx = int(step_index)
    elif timeline:
        idx = int(timeline[-1]["step_index"])
    else:
        idx = 0

    matched_step = next((s for s in timeline if int(s["step_index"]) == idx), None)
    act_log = (matched_step or {}).get("action_log") or {}
    pre_f = act_log.get("pre_action_frame")
    post_f = act_log.get("post_action_frame")
    req = (
        str(operator_request).strip()
        if operator_request is not None and str(operator_request).strip()
        else str(act_log.get("request_or_subgoal") or (assembled.get("goal") or {}).get("raw_request") or "")
    )
    tgt = ((act_log.get("chosen_target") or {}).get("element_name") or "") if isinstance(act_log.get("chosen_target"), Mapping) else ""
    did_summary = (
        f"{act_log.get('actual_action', 'none')} ({act_log.get('tool_name', 'none')})"
        + (f" -> {tgt!r}" if tgt else "")
        if matched_step
        else "no_step_executed_yet"
    )
    entry: dict[str, Any] = {
        "tag_id": f"jank-{uuid.uuid4().hex[:8]}",
        "tagged_at": _utc_iso(),
        "step_index": idx,
        "operator_request": req,
        "on_screen_frame_ref": {
            "pre_frame_id": pre_f.get("frame_id") if isinstance(pre_f, Mapping) else None,
            "pre_frame_path": pre_f.get("path") if isinstance(pre_f, Mapping) else None,
            "post_frame_id": post_f.get("frame_id") if isinstance(post_f, Mapping) else None,
            "post_frame_path": post_f.get("path") if isinstance(post_f, Mapping) else None,
        },
        "agent_said_and_did": {
            "agent_said": str(act_log.get("agent_said") or ""),
            "agent_did": did_summary,
        },
        "expected_instead": str(expected_instead or "").strip(),
        "severity": sev,
    }
    row = {
        "event": "jank_tag",
        "ts": entry["tagged_at"],
        "step_index": idx,
        "jank_tag": entry,
    }
    events_path = rdir / "events.jsonl"
    fd = os.open(events_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(fd, (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    return entry


def assemble_run_timeline(run_dir: Path | str, *, embed_frames: bool = False) -> dict[str, Any]:
    """Reconstruct a single unified timeline from ``events.jsonl`` (tolerating partial/crashed runs)."""
    rdir = Path(run_dir)
    events_path = rdir / "events.jsonl"
    if not events_path.exists():
        raise FileNotFoundError(f"Missing events.jsonl in {rdir}")

    run_meta: dict[str, Any] = {
        "run_id": rdir.name,
        "run_dir": str(rdir),
        "started_at": None,
        "stopped_at": None,
        "stop_reason": None,
        "provider": "",
        "model": "",
        "allow_desktop_control": True,
    }
    goal_dict: Optional[dict[str, Any]] = None
    goal_extraction_dict: Optional[dict[str, Any]] = None
    socket_metrics_dict: Optional[dict[str, Any]] = None
    cost_summary_dict: Optional[dict[str, Any]] = None
    budget_stop_dict: Optional[dict[str, Any]] = None
    doctor_report_dict: Optional[dict[str, Any]] = None
    speech_blocked_events: list[dict[str, Any]] = []
    corrupted_lines = 0

    steps_by_idx: dict[int, dict[str, Any]] = {}
    unattached_jank: list[dict[str, Any]] = []
    clean_stop = False

    for raw_line in events_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            corrupted_lines += 1
            continue
        if not isinstance(ev, Mapping):
            continue

        kind = str(ev.get("event") or "")
        if kind == "run_started":
            run_meta["run_id"] = str(ev.get("run_id") or rdir.name)
            run_meta["started_at"] = ev.get("started_at") or ev.get("ts")
            run_meta["provider"] = str(ev.get("provider") or "")
            run_meta["model"] = str(ev.get("model") or "")
            run_meta["allow_desktop_control"] = bool(ev.get("allow_desktop_control", True))
            if isinstance(ev.get("goal"), Mapping) and goal_dict is None:
                goal_dict = dict(ev["goal"])
            if isinstance(ev.get("goal_extraction"), Mapping) and goal_extraction_dict is None:
                goal_extraction_dict = dict(ev["goal_extraction"])
        elif kind == "goal_locked":
            if isinstance(ev.get("goal"), Mapping):
                goal_dict = dict(ev["goal"])
            if isinstance(ev.get("goal_extraction"), Mapping):
                goal_extraction_dict = dict(ev["goal_extraction"])
        elif kind == "speech_blocked":
            if isinstance(ev.get("speech_blocked"), Mapping):
                speech_blocked_events.append(dict(ev["speech_blocked"]))
        elif kind == "socket_metrics":
            if isinstance(ev.get("socket_metrics"), Mapping):
                socket_metrics_dict = dict(ev["socket_metrics"])
            if isinstance(ev.get("cost_summary"), Mapping):
                cost_summary_dict = dict(ev["cost_summary"])
        elif kind == "budget_exceeded":
            if isinstance(ev.get("budget_stop"), Mapping):
                budget_stop_dict = dict(ev["budget_stop"])
        elif kind == "step_started":
            idx = int(ev.get("step_index") or 0)
            if idx <= 0:
                continue
            steps_by_idx.setdefault(
                idx,
                {
                    "step_index": idx,
                    "status": "partial_interrupted",
                    "action_log": {
                        "timestamp": ev.get("started_at") or ev.get("ts"),
                        "finished_at": None,
                        "step_index": idx,
                        "request_or_subgoal": str(ev.get("request_or_subgoal") or ""),
                        "chosen_target": {
                            "element_name": str((ev.get("arguments") or {}).get("target") or ""),
                            "role": "",
                            "selector_or_tree_path": "",
                        },
                        "targeting_source": "fallback",
                        "pre_action_frame": ev.get("pre_action_frame"),
                        "post_action_frame": None,
                        "agent_said": str(ev.get("agent_said") or ""),
                        "actual_action": str(ev.get("actual_action") or "unknown"),
                        "tool_name": str(ev.get("tool_name") or ""),
                        "arguments": dict(ev.get("arguments") or {}),
                        "outcome": {
                            "status": "interrupted",
                            "ok": False,
                            "verification": "",
                            "error": "run_restarted_or_terminated_mid_step",
                        },
                        "timing": {"total_ms": 0.0, "wait_ms": 0.0, "execution_ms": 0.0},
                    },
                    "decision_record": {
                        "step_index": idx,
                        "target_match_status": "missing",
                        "candidate_count": 0,
                        "candidates": [],
                        "agent_behavior": "stopped",
                        "guessed_on_ambiguity": False,
                        "vision_grounding_description": "",
                        "believed_screen_state": dict(ev.get("believed_screen_state") or {}),
                        "success_condition_checked": "none",
                        "goal_alignment": (
                            evaluate_goal_alignment(
                                RunGoal.from_input(goal_dict),
                                step_request=str(ev.get("request_or_subgoal") or ""),
                                actual_action=str(ev.get("actual_action") or ""),
                                tool_name=str(ev.get("tool_name") or ""),
                                target_name=str((ev.get("arguments") or {}).get("target") or ""),
                                tool_args=ev.get("arguments") if isinstance(ev.get("arguments"), Mapping) else None,
                            )
                            if goal_dict
                            else {"matched": True, "drift_reasons": []}
                        ),
                    },
                    "jank_labels": [],
                },
            )
        elif kind == "action_log":
            idx = int(ev.get("step_index") or 0)
            if idx <= 0 or not isinstance(ev.get("action_log"), Mapping):
                continue
            slot = steps_by_idx.setdefault(idx, {"step_index": idx, "status": "completed", "action_log": {}, "decision_record": {}, "jank_labels": []})
            slot["status"] = "completed"
            slot["action_log"] = dict(ev["action_log"])
        elif kind == "decision_record":
            idx = int(ev.get("step_index") or 0)
            if idx <= 0 or not isinstance(ev.get("decision_record"), Mapping):
                continue
            slot = steps_by_idx.setdefault(idx, {"step_index": idx, "status": "completed", "action_log": {}, "decision_record": {}, "jank_labels": []})
            slot["decision_record"] = dict(ev["decision_record"])
        elif kind == "jank_tag":
            tag = dict(ev["jank_tag"]) if isinstance(ev.get("jank_tag"), Mapping) else None
            if not tag:
                continue
            idx = int(tag.get("step_index") or 0)
            if idx > 0 and idx in steps_by_idx:
                steps_by_idx[idx]["jank_labels"].append(tag)
            elif idx > 0:
                slot = steps_by_idx.setdefault(idx, {"step_index": idx, "status": "partial_interrupted", "action_log": {}, "decision_record": {}, "jank_labels": []})
                slot["jank_labels"].append(tag)
            else:
                unattached_jank.append(tag)
        elif kind == "doctor_report":
            doctor_report_dict = dict(ev["doctor"]) if isinstance(ev.get("doctor"), Mapping) else None
        elif kind == "run_stopped":
            clean_stop = True
            run_meta["stopped_at"] = ev.get("stopped_at") or ev.get("ts")
            run_meta["stop_reason"] = str(ev.get("reason") or "user_stopped")

    ordered_steps = [steps_by_idx[k] for k in sorted(steps_by_idx.keys())]
    has_partial_step = any(s.get("status") != "completed" for s in ordered_steps)

    # Summary statistics for fast triage
    src_counts = {"tree": 0, "vision": 0, "fallback": 0}
    match_counts = {"unique": 0, "ambiguous": 0, "missing": 0}
    behavior_counts = {"acted": 0, "asked": 0, "stopped": 0}
    ambiguity_behavior_counts = {"acted": 0, "asked": 0, "stopped": 0}
    outcome_counts: dict[str, int] = {}
    jank_counts = {"blocked": 0, "wrong": 0, "sloppy": 0}
    drift_steps: list[int] = []
    goal_gate_counts = {"allowed_strong_match": 0, "allowed_weak_match": 0, "refused": 0}
    goal_gate_refused_steps: list[int] = []
    verifier_counts = {"verified_true": 0, "verified_false": 0, "state_changed_true": 0, "state_changed_false": 0}

    for st in ordered_steps:
        al = st.get("action_log") or {}
        dr = st.get("decision_record") or {}
        tsrc = str(al.get("targeting_source") or "fallback")
        if tsrc in src_counts:
            src_counts[tsrc] += 1
        ms = str(dr.get("target_match_status") or "missing")
        if ms in match_counts:
            match_counts[ms] += 1
        beh = str(dr.get("agent_behavior") or "acted")
        if beh in behavior_counts:
            behavior_counts[beh] += 1
            if ms == "ambiguous":
                ambiguity_behavior_counts[beh] += 1
        ost = str((al.get("outcome") or {}).get("status") or "unknown")
        outcome_counts[ost] = outcome_counts.get(ost, 0) + 1
        if not bool((dr.get("goal_alignment") or {}).get("matched", True)):
            drift_steps.append(int(st["step_index"]))
        gg = dr.get("goal_gate")
        if isinstance(gg, Mapping):
            gdec = str(gg.get("decision") or "")
            if gdec in goal_gate_counts:
                goal_gate_counts[gdec] += 1
            if gdec == "refused" or gg.get("allowed") is False:
                goal_gate_refused_steps.append(int(st["step_index"]))
        vf = dr.get("verifier") or (al.get("outcome") or {}).get("verifier")
        if isinstance(vf, Mapping):
            if vf.get("goal_verified") is True:
                verifier_counts["verified_true"] += 1
            else:
                verifier_counts["verified_false"] += 1
            if vf.get("state_changed") is True:
                verifier_counts["state_changed_true"] += 1
            else:
                verifier_counts["state_changed_false"] += 1
        for jl in st.get("jank_labels") or ():
            sev = str(jl.get("severity") or "")
            if sev in jank_counts:
                jank_counts[sev] += 1
    for jl in unattached_jank:
        sev = str(jl.get("severity") or "")
        if sev in jank_counts:
            jank_counts[sev] += 1

    embedded_frames: dict[str, dict[str, Any]] = {}
    if embed_frames:
        for st in ordered_steps:
            al = st.get("action_log") or {}
            for key in ("pre_action_frame", "post_action_frame"):
                fmeta = al.get(key)
                if not isinstance(fmeta, Mapping):
                    continue
                fid = str(fmeta.get("frame_id") or "")
                fpath = Path(str(fmeta.get("path") or ""))
                if not fpath.exists() and fmeta.get("filename"):
                    fpath = rdir / "frames" / str(fmeta["filename"])
                if fid and fpath.is_file() and fid not in embedded_frames:
                    raw_bytes = fpath.read_bytes()
                    embedded_frames[fid] = {
                        "frame_id": fid,
                        "mime_type": str(fmeta.get("mime_type") or "image/jpeg"),
                        "width": fmeta.get("width"),
                        "height": fmeta.get("height"),
                        "sha256": fmeta.get("sha256") or hashlib.sha256(raw_bytes).hexdigest(),
                        "path": str(fpath),
                        "data_base64": base64.b64encode(raw_bytes).decode("ascii"),
                    }

    record: dict[str, Any] = {
        "schema_version": "base_jump_diagnostic_v1",
        "run": {
            **run_meta,
            "status": "completed" if (clean_stop and not has_partial_step) else "partial_or_restarted",
            "corrupted_trailing_lines_ignored": corrupted_lines,
        },
        "goal": goal_dict or RunGoal.from_input(None).to_dict(),
        "goal_extraction": goal_extraction_dict or {
            "source": "deterministic",
            "tokens_in": 0,
            "tokens_out": 0,
            "tokens_total": 0,
            "token_ceiling": GOAL_EXTRACTION_TOKEN_CEILING,
            "within_ceiling": True,
            "ax_dump_sent": False,
            "screen_sent": False,
        },
        "summary": {
            "total_steps": len(ordered_steps),
            "partial_steps": sum(1 for s in ordered_steps if s.get("status") != "completed"),
            "targeting_sources": src_counts,
            "target_match_statuses": match_counts,
            "agent_behaviors": behavior_counts,
            "ambiguity_behaviors": ambiguity_behavior_counts,
            "outcomes": outcome_counts,
            "goal_drift_step_indices": drift_steps,
            "goal_gate_counts": goal_gate_counts,
            "goal_gate_refused_step_indices": goal_gate_refused_steps,
            "verifier_counts": verifier_counts,
            "speech_blocked_count": len(speech_blocked_events),
            "interrupted_steps": sum(
                1
                for s in ordered_steps
                if str(((s.get("action_log") or {}).get("outcome") or {}).get("status") or "") == "interrupted"
            ),
            "jank_counts": jank_counts,
            "total_jank_labels": sum(jank_counts.values()),
            "socket_open_seconds": float((socket_metrics_dict or {}).get("socket_open_seconds") or 0.0),
            "socket_idle_seconds": float((socket_metrics_dict or {}).get("socket_idle_seconds") or 0.0),
            "socket_idle_fraction": float((socket_metrics_dict or {}).get("socket_idle_fraction") or 0.0),
            "socket_cost_usd": float((cost_summary_dict or socket_metrics_dict or {}).get("socket_cost_usd") or 0.0),
            "token_cost_usd": float((cost_summary_dict or {}).get("token_cost_usd") or 0.0),
            "total_cost_usd": float((cost_summary_dict or {}).get("total_cost_usd") or 0.0),
            "budget_exceeded": budget_stop_dict is not None,
            "budget_limit_hit": (budget_stop_dict or {}).get("limit_hit"),
        },
        "socket_metrics": socket_metrics_dict or {},
        "cost_summary": cost_summary_dict or {},
        "budget_stop": budget_stop_dict,
        "doctor_report": doctor_report_dict,
        "timeline": ordered_steps,
        "speech_blocked_events": speech_blocked_events,
        "unattached_jank_labels": unattached_jank,
    }
    record["context_tokens"] = compute_turn_token_breakdown(record)
    if embed_frames:
        record["embedded_frames"] = embedded_frames
    return record


def _render_html_report(record: Mapping[str, Any]) -> str:
    run = record.get("run") or {}
    goal = record.get("goal") or {}
    summary = record.get("summary") or {}
    frames = record.get("embedded_frames") or {}
    timeline = record.get("timeline") or []

    def _esc(val: Any) -> str:
        return html.escape(str(val if val is not None else ""))

    def _img_tag(fmeta: Any, label: str) -> str:
        if not isinstance(fmeta, Mapping):
            return f'<div class="frame-empty">No {_esc(label)} frame</div>'
        fid = str(fmeta.get("frame_id") or "")
        emb = frames.get(fid)
        if isinstance(emb, Mapping) and emb.get("data_base64"):
            uri = f"data:{emb.get('mime_type', 'image/jpeg')};base64,{emb['data_base64']}"
            return (
                f'<figure><img src="{uri}" alt="{_esc(fid)}"/>'
                f'<figcaption>{_esc(label)} ({_esc(fid)}, {_esc(fmeta.get("width"))}x{_esc(fmeta.get("height"))})</figcaption></figure>'
            )
        return f'<div class="frame-empty">{_esc(label)}: {_esc(fmeta.get("path") or fid)}</div>'

    rows_html: list[str] = []
    for st in timeline:
        idx = st.get("step_index")
        al = st.get("action_log") or {}
        dr = st.get("decision_record") or {}
        janks = st.get("jank_labels") or []
        out = al.get("outcome") or {}
        tgt = al.get("chosen_target") or {}
        ga = dr.get("goal_alignment") or {}
        timing = al.get("timing") or {}

        jank_html = ""
        for jl in janks:
            sev = str(jl.get("severity") or "wrong")
            said_did = jl.get("agent_said_and_did") if isinstance(jl.get("agent_said_and_did"), Mapping) else {}
            fref = jl.get("on_screen_frame_ref") if isinstance(jl.get("on_screen_frame_ref"), Mapping) else {}
            frame_pair = "/".join(
                str(x)
                for x in (fref.get("pre_frame_id"), fref.get("post_frame_id"))
                if x
            )
            jank_html += (
                f'<div class="jank jank-{_esc(sev)}">'
                f'<strong>JANK [{_esc(sev.upper())}]</strong> '
                f'Asked: <em>{_esc(jl.get("operator_request"))}</em> | '
                f'Did: <code>{_esc(said_did.get("agent_did"))}</code>'
                + (f' (frames: <code>{_esc(frame_pair)}</code>)' if frame_pair else "")
                + f' | Expected instead: <strong>{_esc(jl.get("expected_instead"))}</strong>'
                f"</div>"
            )

        drift_badge = (
            '<span class="badge ok">Goal matched</span>'
            if ga.get("matched", True)
            else f'<span class="badge err">Goal drift: {_esc(", ".join(ga.get("drift_reasons") or []))}</span>'
        )
        cands = list(dr.get("candidates") or ())
        cands_line = ""
        if len(cands) > 1:
            cand_summaries = [
                f"{c.get('label', '')!r}@({c.get('x', '?')},{c.get('y', '?')}) [{c.get('tree_path', '')}]"
                for c in cands[:5]
                if isinstance(c, Mapping)
            ]
            if cand_summaries:
                cands_line = f'<div><strong>Competing candidates:</strong> {_esc("; ".join(cand_summaries))}</div>'
        out_parts: list[str] = []
        if out.get("verification"):
            out_parts.append(f'verification={out.get("verification")}')
        if "acted" in out:
            out_parts.append(f'acted={out.get("acted")}')
        if out.get("error"):
            out_parts.append(f'error={out.get("error")}')
        if not out_parts:
            out_parts.append(f'ok={out.get("ok")}')
        intr_meta = out.get("interrupted") if isinstance(out.get("interrupted"), Mapping) else None
        intr_html = ""
        if out.get("status") == "interrupted" or intr_meta is not None:
            trig = str((intr_meta or {}).get("trigger") or "user_interrupt")
            what = str((intr_meta or {}).get("what_was_interrupted") or al.get("request_or_subgoal") or al.get("tool_name") or "action")
            ph = str((intr_meta or {}).get("phase") or "in_flight")
            prog = str((intr_meta or {}).get("progress") or "")
            intr_html = (
                f'<div class="jank jank-blocked">'
                f'<strong>HARD STOP / USER INTERRUPT [{_esc(trig)}]</strong> '
                f'Aborted: <code>{_esc(what)}</code> | '
                f'Phase: <code>{_esc(ph)}</code>'
                + (f' (<code>{_esc(prog)}</code>)' if prog else "")
                + f' | acted=<code>{_esc(out.get("acted", False))}</code> | user_intervened=<code>True</code>'
                f"</div>"
            )
        warm_badge = (
            f'<span class="badge">{_esc(timing.get("warm_state"))}</span>'
            if timing.get("warm_state")
            else ""
        )
        pt_map = timing.get("phase_timings_ms") if isinstance(timing.get("phase_timings_ms"), Mapping) else {}
        phase_line = ""
        if pt_map:
            pt_parts = [f"{k}={v}ms" for k, v in pt_map.items() if k != "total_ms"]
            if pt_parts:
                phase_line = f'<div><strong>Phase timings:</strong> <code>{_esc(" | ".join(pt_parts))}</code></div>'
        disp_total_ms = round(
            max(float(timing.get("total_ms") or 0.0), float(pt_map.get("total_ms") or 0.0)),
            1,
        )
        rows_html.append(
            f'<section class="step">'
            f'<header><h3>Step #{_esc(idx)} - {_esc(al.get("actual_action"))} ({_esc(al.get("tool_name"))})</h3>'
            f'<span class="badge">{_esc(al.get("targeting_source"))}</span>'
            f"{warm_badge}"
            f'<span class="badge">{_esc(dr.get("target_match_status"))} / {_esc(dr.get("agent_behavior"))}</span>'
            f'<span class="badge{" err" if out.get("status") == "interrupted" else ""}">{_esc(out.get("status"))} ({_esc(disp_total_ms)} ms, wait {_esc(timing.get("wait_ms"))} ms)</span>'
            f"{drift_badge}</header>"
            f"{intr_html}"
            f"{jank_html}"
            f'<div class="meta">'
            f'<div><strong>Request:</strong> {_esc(al.get("request_or_subgoal"))}</div>'
            f'<div><strong>Target:</strong> {_esc(tgt.get("element_name"))} | role={_esc(tgt.get("role"))} | path={_esc(tgt.get("selector_or_tree_path"))}</div>'
            f'<div><strong>Agent said:</strong> {_esc(al.get("agent_said"))}</div>'
            f'<div><strong>Decision:</strong> candidates={_esc(dr.get("candidate_count"))}, guessed={_esc(dr.get("guessed_on_ambiguity"))}, '
            f'vision_desc={_esc(dr.get("vision_grounding_description"))}, checked={_esc(dr.get("success_condition_checked"))}</div>'
            f"{cands_line}"
            f"{phase_line}"
            f'<div><strong>Outcome detail:</strong> {_esc(" | ".join(out_parts))}</div>'
            f"</div>"
            f'<div class="frames">{_img_tag(al.get("pre_action_frame"), "Pre-action")}{_img_tag(al.get("post_action_frame"), "Post-action")}</div>'
            f"</section>"
        )

    return (
        "<!doctype html><html><head><meta charset='utf-8'/>"
        f"<title>Basejump Run {_esc(run.get('run_id'))}</title>"
        "<style>"
        "body{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;background:#0f172a;color:#e2e8f0;margin:20px;line-height:1.45;}"
        "h1,h2,h3{margin:0 0 8px 0;} .card,.step{background:#1e293b;border:1px solid #334155;border-radius:10px;padding:14px;margin-bottom:14px;}"
        ".step header{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:8px;}"
        ".badge{background:#334155;padding:2px 8px;border-radius:999px;font-size:12px;}"
        ".badge.ok{background:#14532d;color:#bbf7d0;} .badge.err{background:#7f1d1d;color:#fecaca;}"
        ".jank{padding:8px 10px;border-radius:8px;margin:6px 0;font-size:13px;}"
        ".jank-blocked{background:#7f1d1d;color:#fee2e2;} .jank-wrong{background:#7c2d12;color:#ffedd5;} .jank-sloppy{background:#713f12;color:#fef9c3;}"
        ".meta{font-size:13px;display:grid;gap:4px;margin-bottom:10px;}"
        ".frames{display:grid;grid-template-columns:1fr 1fr;gap:12px;} figure{margin:0;} img{max-width:100%;border-radius:6px;border:1px solid #475569;}"
        "figcaption,.frame-empty{font-size:12px;color:#94a3b8;margin-top:4px;}"
        "</style></head><body>"
        f"<h1>Basejump Diagnostic Timeline - {_esc(run.get('run_id'))}</h1>"
        f"<div class='card'><strong>Status:</strong> {_esc(run.get('status'))} | "
        f"<strong>Model:</strong> {_esc(run.get('provider'))}:{_esc(run.get('model'))} | "
        f"<strong>Steps:</strong> {_esc(summary.get('total_steps'))} | "
        f"<strong>Jank labels:</strong> {_esc(summary.get('total_jank_labels'))} ({_esc(summary.get('jank_counts'))})<br/>"
        f"<strong>Fixed Goal:</strong> verb=<code>{_esc(goal.get('verb'))}</code>, target=<code>{_esc(goal.get('target'))}</code>, "
        f"success=<code>{_esc(goal.get('success_condition'))}</code>, prohibited=<code>{_esc(goal.get('prohibited_actions'))}</code></div>"
        + "".join(rows_html)
        + "</body></html>"
    )


def measure_diagnostic_runs(
    records_or_dirs: Sequence[Mapping[str, Any] | Path | str],
    *,
    live_duplex_rate_per_min_usd: float = 0.105,
    base_live_step_tokens_in: int = 2304,
    base_live_step_tokens_out: int = 96,
) -> dict[str, Any]:
    """Compute Work Item 4 measurements directly from 3-layer Basejump run records.

    Calculates:
    - steps_per_successful_task
    - failure_classes: goal_drift, ambiguous_target_not_detected,
      wrong_target_chosen_confidently, no_success_check, harness_or_timing
    - cost_per_step (HTTP tokens only and Live Duplex AV socket open)
    - latency_per_step (mean and median ms)
    - goal_gate refusals and inspection correctness
    """
    from distr.core.cost_ledger.pricing import estimate_provider_cost_usd

    records: list[dict[str, Any]] = []
    for item in records_or_dirs:
        if isinstance(item, Mapping):
            records.append(dict(item))
        else:
            records.append(assemble_run_timeline(Path(item), embed_frames=False))

    total_runs = len(records)
    successful_task_steps: list[int] = []
    total_steps = 0
    latencies_ms: list[float] = []
    exec_latencies_ms: list[float] = []
    http_costs_usd: list[float] = []
    duplex_costs_usd: list[float] = []
    task_open_seconds_list: list[float] = []
    task_idle_seconds_list: list[float] = []
    task_socket_costs_usd: list[float] = []
    task_token_costs_usd: list[float] = []
    task_total_costs_usd: list[float] = []
    succ_socket_costs_usd: list[float] = []
    succ_token_costs_usd: list[float] = []
    succ_total_costs_usd: list[float] = []

    failure_classes = {
        "goal_drift": 0,
        "ambiguous_target_not_detected": 0,
        "wrong_target_chosen_confidently": 0,
        "no_success_check": 0,
        "harness_or_timing": 0,
    }
    gate_total = 0
    gate_refused = 0
    gate_weak_allowed = 0
    gate_correct_refusals = 0
    gate_false_positive_refusals = 0
    speech_claims_blocked = 0

    def _frames_visually_changed(al_map: Mapping[str, Any], rec_map: Mapping[str, Any]) -> bool:
        from PIL import Image
        from distr.core.agent.services.live.live_control import WindowControl

        pre_meta = al_map.get("pre_action_frame")
        post_meta = al_map.get("post_action_frame")
        if not isinstance(pre_meta, Mapping) or not isinstance(post_meta, Mapping):
            return False
        embedded = rec_map.get("embedded_frames") or {}

        def _load_sig(meta: Mapping[str, Any]) -> Optional[bytes]:
            p = meta.get("path")
            if p and Path(str(p)).is_file():
                try:
                    with Image.open(str(p)) as im:
                        return WindowControl.signature_from_image(im.convert("RGB"))
                except Exception:
                    pass
            fid = str(meta.get("frame_id") or "")
            if fid and isinstance(embedded.get(fid), Mapping) and embedded[fid].get("data_base64"):
                try:
                    raw = base64.b64decode(str(embedded[fid]["data_base64"]))
                    with Image.open(BytesIO(raw)) as im:
                        return WindowControl.signature_from_image(im.convert("RGB"))
                except Exception:
                    pass
            return None

        s1 = _load_sig(pre_meta)
        s2 = _load_sig(post_meta)
        return bool(s1 and s2 and WindowControl.visual_changed(s1, s2))

    for rec in records:
        timeline = list(rec.get("timeline") or ())
        goal_ext = rec.get("goal_extraction") or {}
        run_info = rec.get("run") or {}
        run_provider = str(run_info.get("provider") or "gemini")
        speech_claims_blocked += int((rec.get("summary") or {}).get("speech_blocked_count") or len(rec.get("speech_blocked_events") or ()))

        goal_ext_cost = float(goal_ext.get("cost_usd") or 0.0)
        run_verified_done = False
        run_token_cost_sum = 0.0
        run_step_socket_sec_sum = 0.0

        for idx_pos, st in enumerate(timeline):
            total_steps += 1
            al = st.get("action_log") or {}
            dr = st.get("decision_record") or {}
            out = al.get("outcome") or {}
            timing = al.get("timing") or {}

            t_ms = float(timing.get("total_ms") or 0.0)
            e_ms = float(timing.get("execution_ms") or 0.0)
            latencies_ms.append(t_ms)
            exec_latencies_ms.append(e_ms)

            # Cost accounting per step
            step_cost_info = al.get("cost") or {}
            aux_http_cost = float(step_cost_info.get("http_cost_usd") or 0.0)
            if idx_pos == 0:
                aux_http_cost += goal_ext_cost
            if str(al.get("targeting_source") or "") == "vision" and aux_http_cost == 0.0:
                # Stage 2 vision grounder 1920px frame (~1290 image + ~140 prompt tokens in, ~45 out)
                aux_http_cost += estimate_provider_cost_usd(provider="deepseek", tokens_in=1430, tokens_out=45)
            base_http = estimate_provider_cost_usd(
                provider=run_provider or "gemini",
                tokens_in=base_live_step_tokens_in,
                tokens_out=base_live_step_tokens_out,
            )
            step_http_total = base_http + aux_http_cost
            # Live Duplex open socket cost: session clock time during step + Live tool tokens
            socket_sec = max(0.05, t_ms / 1000.0)
            socket_av_cost = (socket_sec / 60.0) * float(live_duplex_rate_per_min_usd)
            http_costs_usd.append(step_http_total)
            duplex_costs_usd.append(step_http_total + socket_av_cost)
            run_token_cost_sum += step_http_total
            run_step_socket_sec_sum += socket_sec

            # Goal gate inspection
            gg = dr.get("goal_gate")
            ga = dr.get("goal_alignment") or {}
            beh = str(dr.get("agent_behavior") or "acted")
            ms = str(dr.get("target_match_status") or "missing")
            ok = bool(out.get("ok", False))
            vf = dr.get("verifier") or out.get("verifier")

            refused_by_gate = False
            if isinstance(gg, Mapping):
                gate_total += 1
                if gg.get("decision") == "allowed_weak_match" or gg.get("weak_match") is True:
                    gate_weak_allowed += 1
                if gg.get("decision") == "refused" or gg.get("allowed") is False:
                    refused_by_gate = True
                    gate_refused += 1
                    # Inspection check: refusal is correct if step truly contradicted RunGoal
                    # (prohibited action, visual-only verb mutating attempt, or field-edit navigate-away)
                    contradicted_field = gg.get("contradicted_field")
                    has_alignment_violation = not bool(ga.get("matched", True)) or str(gg.get("reason_code") or "").startswith("navigate_")
                    if contradicted_field in ("verb", "prohibited_actions") and has_alignment_violation:
                        gate_correct_refusals += 1
                    else:
                        gate_false_positive_refusals += 1

            goal_verb_now = str((rec.get("goal") or {}).get("verb") or "")
            verif_str = str(out.get("verification") or "")
            verif_low = verif_str.strip().lower()
            explicit_verif_failed = (
                verif_low
                in (
                    "unconfirmed",
                    "unverified",
                    "unclear",
                    "background_sent_unconfirmed",
                    "foreground_sent_unconfirmed",
                )
                or verif_low.startswith(("answer=no", "answer=unclear", "answer=unverified"))
            )
            explicit_verif_passed = bool(verif_str) and not explicit_verif_failed and verif_low != "none"
            legacy_effect_observed = (
                not explicit_verif_failed
                and (
                    explicit_verif_passed
                    or _frames_visually_changed(al, rec)
                    or (str(al.get("actual_action") or "") == "annotate" and goal_verb_now in ("draw", "inspect"))
                )
            )
            # Check whether this step achieved verified task completion
            if isinstance(vf, Mapping):
                if vf.get("goal_verified") is True and vf.get("state_changed") is True:
                    run_verified_done = True
            elif ok and bool(ga.get("matched", True)) and legacy_effect_observed:
                if idx_pos == len(timeline) - 1:
                    run_verified_done = True

            # Failure class attribution (executed failures that escaped or hit a failure mode)
            agent_said = str(al.get("agent_said") or "")
            claimed_success, _ = is_spoken_success_claim(agent_said)

            # 1. no_success_check: agent uttered an unblocked success claim while state_changed=False,
            #    goal_verified=False, ok=False, or check() answered no / verification was unconfirmed.
            state_unconfirmed = (
                (isinstance(vf, Mapping) and (not vf.get("state_changed") or not vf.get("goal_verified")))
                or (vf is None and (not ok or not legacy_effect_observed or not bool(ga.get("matched", True))))
            )
            if claimed_success and state_unconfirmed and not refused_by_gate:
                failure_classes["no_success_check"] += 1

            # 2. goal_drift: mutating/executed action violated RunGoal (not prevented pre-action by gate!)
            if beh == "acted" and not refused_by_gate and not bool(ga.get("matched", True)):
                reasons = list(ga.get("drift_reasons") or ())
                if any(r.startswith(("verb_drift:", "prohibited_action:", "request_drift:")) for r in reasons):
                    failure_classes["goal_drift"] += 1
                elif any(r.startswith("target_drift:") for r in reasons):
                    # Acting confidently on the wrong named target
                    failure_classes["wrong_target_chosen_confidently"] += 1

            # 3. ambiguous_target_not_detected: acted on ambiguous target instead of asking or stopping
            if beh == "acted" and ms == "ambiguous":
                failure_classes["ambiguous_target_not_detected"] += 1
            elif beh == "acted" and bool(dr.get("guessed_on_ambiguity")) and str(al.get("targeting_source") or "") == "fallback":
                failure_classes["wrong_target_chosen_confidently"] += 1

            # 4. harness_or_timing: timeout, interrupted, foreground_denied, input_unavailable
            err_l = str(out.get("error") or "").lower()
            if str(out.get("status") or "") in ("timeout", "interrupted") or any(
                k in err_l for k in ("foreground_denied", "input_unavailable", "window changed", "superseded")
            ):
                failure_classes["harness_or_timing"] += 1

        if run_verified_done and len(timeline) > 0:
            successful_task_steps.append(len(timeline))

        sock_meta = rec.get("socket_metrics") if isinstance(rec.get("socket_metrics"), Mapping) else {}
        cost_meta = rec.get("cost_summary") if isinstance(rec.get("cost_summary"), Mapping) else {}
        if sock_meta and "socket_open_seconds" in sock_meta:
            r_open_s = float(sock_meta.get("socket_open_seconds") or 0.0)
            r_idle_s = float(sock_meta.get("socket_idle_seconds") or 0.0)
        else:
            r_open_s = run_step_socket_sec_sum
            r_idle_s = 0.0
        r_sock_cost = (
            float(cost_meta["socket_cost_usd"])
            if "socket_cost_usd" in cost_meta
            else (
                float(sock_meta["socket_cost_usd"])
                if "socket_cost_usd" in sock_meta
                else (r_open_s / 60.0) * float(live_duplex_rate_per_min_usd)
            )
        )
        r_tok_cost = (
            float(cost_meta["token_cost_usd"])
            if "token_cost_usd" in cost_meta
            else (run_token_cost_sum if timeline else goal_ext_cost)
        )
        r_tot_cost = (
            float(cost_meta["total_cost_usd"])
            if "total_cost_usd" in cost_meta
            else (r_sock_cost + r_tok_cost)
        )
        task_open_seconds_list.append(r_open_s)
        task_idle_seconds_list.append(r_idle_s)
        task_socket_costs_usd.append(r_sock_cost)
        task_token_costs_usd.append(r_tok_cost)
        task_total_costs_usd.append(r_tot_cost)
        if run_verified_done and len(timeline) > 0:
            succ_socket_costs_usd.append(r_sock_cost)
            succ_token_costs_usd.append(r_tok_cost)
            succ_total_costs_usd.append(r_tot_cost)

    def _median(vals: Sequence[float]) -> float:
        if not vals:
            return 0.0
        s = sorted(vals)
        mid = len(s) // 2
        return float(s[mid]) if len(s) % 2 == 1 else (float(s[mid - 1]) + float(s[mid])) / 2.0

    mean_steps = (sum(successful_task_steps) / len(successful_task_steps)) if successful_task_steps else 0.0
    return {
        "runs_measured": total_runs,
        "successful_tasks": len(successful_task_steps),
        "total_steps": total_steps,
        "steps_per_successful_task": {
            "mean": round(mean_steps, 2),
            "median": round(_median(successful_task_steps), 2),
            "per_task_steps": successful_task_steps,
        },
        "failure_classes": failure_classes,
        "total_failures": sum(failure_classes.values()),
        "cost_per_step_usd": {
            "http_tokens_mean": round(sum(http_costs_usd) / len(http_costs_usd), 6) if http_costs_usd else 0.0,
            "live_duplex_mean": round(sum(duplex_costs_usd) / len(duplex_costs_usd), 6) if duplex_costs_usd else 0.0,
            "total_http_usd": round(sum(http_costs_usd), 6),
            "total_live_duplex_usd": round(sum(duplex_costs_usd), 6),
        },
        "latency_per_step_ms": {
            "total_mean_ms": round(sum(latencies_ms) / len(latencies_ms), 1) if latencies_ms else 0.0,
            "total_median_ms": round(_median(latencies_ms), 1),
            "execution_mean_ms": round(sum(exec_latencies_ms) / len(exec_latencies_ms), 1) if exec_latencies_ms else 0.0,
            "execution_median_ms": round(_median(exec_latencies_ms), 1),
        },
        "goal_gate": {
            "evaluated_steps": gate_total,
            "refused_count": gate_refused,
            "refusal_rate": round(gate_refused / gate_total, 4) if gate_total else 0.0,
            "correct_refusals_on_inspection": gate_correct_refusals,
            "false_positive_refusals_on_inspection": gate_false_positive_refusals,
            "refusal_precision": round(gate_correct_refusals / gate_refused, 4) if gate_refused else None,
            "weak_match_allowed_count": gate_weak_allowed,
        },
        "speech_gate": {
            "blocked_unverified_claims": speech_claims_blocked,
        },
        "socket_lifetime": {
            "total_open_seconds": round(sum(task_open_seconds_list), 4),
            "mean_open_seconds_per_task": round(sum(task_open_seconds_list) / len(task_open_seconds_list), 4)
            if task_open_seconds_list
            else 0.0,
            "total_idle_seconds": round(sum(task_idle_seconds_list), 4),
            "mean_idle_seconds_per_task": round(sum(task_idle_seconds_list) / len(task_idle_seconds_list), 4)
            if task_idle_seconds_list
            else 0.0,
            "overall_idle_fraction": round(sum(task_idle_seconds_list) / sum(task_open_seconds_list), 4)
            if sum(task_open_seconds_list) > 0
            else 0.0,
        },
        "cost_per_task_usd": {
            "socket_cost_mean_usd": round(sum(task_socket_costs_usd) / len(task_socket_costs_usd), 6)
            if task_socket_costs_usd
            else 0.0,
            "token_cost_mean_usd": round(sum(task_token_costs_usd) / len(task_token_costs_usd), 6)
            if task_token_costs_usd
            else 0.0,
            "total_cost_mean_usd": round(sum(task_total_costs_usd) / len(task_total_costs_usd), 6)
            if task_total_costs_usd
            else 0.0,
            "successful_socket_cost_mean_usd": round(sum(succ_socket_costs_usd) / len(succ_socket_costs_usd), 6)
            if succ_socket_costs_usd
            else 0.0,
            "successful_token_cost_mean_usd": round(sum(succ_token_costs_usd) / len(succ_token_costs_usd), 6)
            if succ_token_costs_usd
            else 0.0,
            "successful_total_cost_mean_usd": round(sum(succ_total_costs_usd) / len(succ_total_costs_usd), 6)
            if succ_total_costs_usd
            else 0.0,
        },
    }


def measure_retry_and_ambiguity_costs(
    records_or_dirs: Sequence[Mapping[str, Any] | Path | str],
    *,
    live_duplex_rate_per_min_usd: float = 0.105,
    base_live_step_tokens_in: int = 2304,
    base_live_step_tokens_out: int = 96,
    inter_step_socket_gap_s: float = 3.08,
    clarification_socket_s: float = 2.40,
) -> dict[str, Any]:
    """Compute Work Item 3 (Retry Waste) and Work Item 4 (Ask vs Guess) measured costs."""
    from distr.core.cost_ledger.pricing import estimate_provider_cost_usd

    records: list[dict[str, Any]] = []
    for item in records_or_dirs:
        if isinstance(item, Mapping):
            records.append(dict(item))
        else:
            records.append(assemble_run_timeline(Path(item), embed_frames=False))

    n_tasks = max(1, len(records))
    total_steps = 0
    failed_steps = 0
    retry_steps = 0
    retry_causes: dict[str, int] = {}
    failed_episode_costs_usd: list[float] = []
    task_retry_socket_costs: list[float] = []
    task_retry_token_costs: list[float] = []

    guessed_episodes_cost_usd: list[float] = []
    guessed_episodes_socket_s: list[float] = []
    guessed_episodes_steps: list[int] = []
    asked_episodes_cost_usd: list[float] = []
    asked_episodes_socket_s: list[float] = []
    asked_episodes_steps: list[int] = []

    rate_per_sec = float(live_duplex_rate_per_min_usd) / 60.0

    for rec in records:
        timeline = list(rec.get("timeline") or ())
        run_info = rec.get("run") or {}
        prov = str(run_info.get("provider") or "gemini")
        sock_meta = rec.get("socket_metrics") if isinstance(rec.get("socket_metrics"), Mapping) else {}
        has_measured_sock = bool(sock_meta and "socket_open_seconds" in sock_meta)
        rec_open_s = float(sock_meta.get("socket_open_seconds") or 0.0) if has_measured_sock else 0.0
        per_step_sock_s = (
            (rec_open_s / len(timeline))
            if (has_measured_sock and timeline)
            else None
        )

        prev_failed = False
        r_retry_sock_usd = 0.0
        r_retry_tok_usd = 0.0

        for idx, st in enumerate(timeline):
            total_steps += 1
            al = st.get("action_log") or {}
            dr = st.get("decision_record") or {}
            out = al.get("outcome") or {}
            vf = dr.get("verifier") or out.get("verifier")
            timing = al.get("timing") or {}

            step_exec_s = max(0.20, float(timing.get("total_ms") or 0.0) / 1000.0)
            step_sock_s = per_step_sock_s if per_step_sock_s is not None else (step_exec_s + float(inter_step_socket_gap_s))
            step_sock_usd = step_sock_s * rate_per_sec
            step_tok_usd = estimate_provider_cost_usd(
                provider=prov,
                tokens_in=base_live_step_tokens_in + (1430 if al.get("targeting_source") == "vision" else 0),
                tokens_out=base_live_step_tokens_out,
            )

            ok = bool(out.get("ok", False))
            verif_str = str(out.get("verification") or "")
            beh = str(dr.get("agent_behavior") or "acted")
            ms = str(dr.get("target_match_status") or "missing")
            is_unconfirmed = verif_str in ("unconfirmed", "background_sent_unconfirmed", "foreground_sent_unconfirmed")
            is_clarify_ask = (beh == "asked" and ms == "ambiguous")
            step_failed = (not is_clarify_ask) and (
                not ok
                or is_unconfirmed
                or (
                    isinstance(vf, Mapping)
                    and (
                        vf.get("goal_verified") is False
                        or str(vf.get("answer") or "").strip().lower() in ("unclear", "unverified", "no")
                        or (not vf.get("state_changed") and al.get("tool_name") not in ("find", "check", "wait"))
                    )
                )
            )

            if prev_failed:
                retry_steps += 1
                r_retry_sock_usd += step_sock_usd
                r_retry_tok_usd += step_tok_usd

            if step_failed:
                failed_steps += 1
                err_txt = str(out.get("error") or out.get("status") or "").lower()
                if is_unconfirmed or "no confirmed visual change" in err_txt or "no_visual_change" in err_txt:
                    cause = "unconfirmed_pointer_or_row_click"
                elif "target_not_found" in err_txt:
                    cause = "dropped_ref_or_target_not_found"
                elif "tab_not_found" in err_txt:
                    cause = "browser_tab_title_mismatch"
                elif "goal_gate" in err_txt or (dr.get("goal_gate") or {}).get("allowed") is False:
                    cause = "goal_gate_refused"
                else:
                    cause = "other_failed_action"
                retry_causes[cause] = retry_causes.get(cause, 0) + 1
                r_retry_sock_usd += step_sock_usd
                r_retry_tok_usd += step_tok_usd
                # Full cost of a failed step: wasted step + inter-step socket gap + correction step
                next_corr_usd = (step_sock_usd + step_tok_usd) if (idx + 1 < len(timeline)) else 0.0
                failed_episode_costs_usd.append(step_sock_usd + step_tok_usd + next_corr_usd)
                prev_failed = True
            else:
                prev_failed = False

            # Ambiguity Guess vs Ask tracking
            if ms == "ambiguous" or bool(dr.get("guessed_on_ambiguity")):
                if beh == "acted":
                    # Guessed on ambiguity: wasted wrong action + remaining recovery actions in run
                    rem_steps = max(2, len(timeline) - idx)
                    g_sock_s = rem_steps * step_sock_s
                    g_cost = rem_steps * (step_sock_usd + step_tok_usd)
                    guessed_episodes_socket_s.append(g_sock_s)
                    guessed_episodes_cost_usd.append(g_cost)
                    guessed_episodes_steps.append(rem_steps)
                elif beh == "asked":
                    # Asked 1 clarifying question + 1 resolved action
                    a_sock_s = (
                        (2 * per_step_sock_s)
                        if per_step_sock_s is not None
                        else (float(clarification_socket_s) + step_exec_s + 0.85)
                    )
                    a_cost = (a_sock_s * rate_per_sec) + (2 * step_tok_usd)
                    asked_episodes_socket_s.append(a_sock_s)
                    asked_episodes_cost_usd.append(a_cost)
                    asked_episodes_steps.append(2)

        task_retry_socket_costs.append(r_retry_sock_usd)
        task_retry_token_costs.append(r_retry_tok_usd)

    leading_cause = max(retry_causes.items(), key=lambda kv: kv[1])[0] if retry_causes else "none"
    return {
        "tasks_measured": len(records),
        "total_steps": total_steps,
        "failed_steps": failed_steps,
        "retry_steps": retry_steps,
        "retry_rate_per_step": round(retry_steps / total_steps, 4) if total_steps else 0.0,
        "retries_per_task": round(retry_steps / n_tasks, 3),
        "avg_failed_step_full_cost_usd": round(
            sum(failed_episode_costs_usd) / len(failed_episode_costs_usd), 6
        )
        if failed_episode_costs_usd
        else 0.0,
        "retry_cost_per_task_usd": {
            "socket_cost_usd": round(sum(task_retry_socket_costs) / n_tasks, 6),
            "token_cost_usd": round(sum(task_retry_token_costs) / n_tasks, 6),
            "total_cost_usd": round((sum(task_retry_socket_costs) + sum(task_retry_token_costs)) / n_tasks, 6),
        },
        "leading_retry_cause": leading_cause,
        "retry_causes": retry_causes,
        "ambiguity_comparison": {
            "guessed": {
                "episodes": len(guessed_episodes_cost_usd),
                "mean_steps": round(sum(guessed_episodes_steps) / len(guessed_episodes_steps), 2)
                if guessed_episodes_steps
                else 0.0,
                "mean_socket_seconds": round(sum(guessed_episodes_socket_s) / len(guessed_episodes_socket_s), 3)
                if guessed_episodes_socket_s
                else 0.0,
                "mean_cost_usd": round(sum(guessed_episodes_cost_usd) / len(guessed_episodes_cost_usd), 6)
                if guessed_episodes_cost_usd
                else 0.0,
            },
            "asked": {
                "episodes": len(asked_episodes_cost_usd),
                "mean_steps": round(sum(asked_episodes_steps) / len(asked_episodes_steps), 2)
                if asked_episodes_steps
                else 0.0,
                "mean_socket_seconds": round(sum(asked_episodes_socket_s) / len(asked_episodes_socket_s), 3)
                if asked_episodes_socket_s
                else 0.0,
                "mean_cost_usd": round(sum(asked_episodes_cost_usd) / len(asked_episodes_cost_usd), 6)
                if asked_episodes_cost_usd
                else 0.0,
            },
        },
    }


def export_run_record(
    run_dir: Path | str,
    *,
    output_path: Path | str,
    format: str = "json",
    embed_frames: bool = True,
) -> Path:
    """Assemble and write a single-file Basejump run timeline (JSON or self-contained HTML)."""
    fmt = (format or "json").strip().lower()
    record = assemble_run_timeline(run_dir, embed_frames=embed_frames)
    out = Path(output_path)
    out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if fmt == "html":
        out.write_text(_render_html_report(record), encoding="utf-8")
    else:
        out.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    return out


def _cli_main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Basejump Live three-layer diagnostic tagger and exporter.")
    parser.add_argument("--root", default=None, help="Override Basejump logs root directory.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_tag = sub.add_parser("tag", help="Tag the current or most recent step of a Basejump run as jank.")
    p_tag.add_argument("severity", choices=sorted(VALID_JANK_SEVERITIES), help="blocked | wrong | sloppy")
    p_tag.add_argument("expected", nargs="?", default="", help="Short note describing what was expected instead.")
    p_tag.add_argument("--step", type=int, default=None, help="Explicit 1-based step index (defaults to current/last).")
    p_tag.add_argument("--asked", default=None, help="Optional override for what the operator asked for.")
    p_tag.add_argument("--run", default=None, help="Run ID or path (defaults to active/latest run).")

    p_exp = sub.add_parser("export", help="Export a Basejump run into a single timeline file.")
    p_exp.add_argument("--run", default=None, help="Run ID or path (defaults to active/latest run).")
    p_exp.add_argument("--out", default=None, help="Output file path (.json or .html).")
    p_exp.add_argument("--format", choices=["json", "html"], default=None, help="Export format (json or html).")
    p_exp.add_argument("--no-embed-frames", action="store_true", help="Reference frame paths without base64 embedding.")

    p_list = sub.add_parser("list", help="List recent Basejump diagnostic runs.")
    p_list.add_argument("--limit", type=int, default=10)

    p_meas = sub.add_parser("measure", help="Compute quantitative gate, failure, cost, and latency metrics across runs.")
    p_meas.add_argument("--limit", type=int, default=20, help="Max runs under --root to aggregate.")
    p_meas.add_argument("--run", action="append", default=None, help="Specific run ID(s) or directory path(s).")

    ns = parser.parse_args(argv)
    if ns.cmd == "measure":
        targets: list[Path] = []
        if ns.run:
            for r in ns.run:
                targets.append(resolve_latest_run_dir(ns.root, r))
        else:
            runs_root = default_runs_root(ns.root) / "runs"
            if runs_root.is_dir():
                targets = sorted((p for p in runs_root.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True)[: max(1, ns.limit)]
        report = measure_diagnostic_runs(targets)
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0
    if ns.cmd == "tag":
        rdir = resolve_latest_run_dir(ns.root, ns.run)
        entry = tag_external_run_jank(
            rdir,
            severity=ns.severity,
            expected_instead=ns.expected,
            step_index=ns.step,
            operator_request=ns.asked,
        )
        print(json.dumps({"ok": True, "run_id": rdir.name, "jank_tag": entry}, ensure_ascii=False))
        return 0

    if ns.cmd == "export":
        rdir = resolve_latest_run_dir(ns.root, ns.run)
        fmt = ns.format
        if fmt is None:
            fmt = "html" if (ns.out and str(ns.out).lower().endswith(".html")) else "json"
        ext = ".html" if fmt == "html" else ".json"
        out = Path(ns.out) if ns.out else (rdir / f"export_{rdir.name}{ext}")
        export_run_record(rdir, output_path=out, format=fmt, embed_frames=not ns.no_embed_frames)
        print(str(out))
        return 0

    if ns.cmd == "list":
        root = default_runs_root(ns.root) / "runs"
        rows = []
        if root.is_dir():
            for d in sorted((p for p in root.iterdir() if p.is_dir()), key=lambda p: p.name, reverse=True)[: max(1, ns.limit)]:
                try:
                    rec = assemble_run_timeline(d, embed_frames=False)
                    rows.append({
                        "run_id": rec["run"]["run_id"],
                        "status": rec["run"]["status"],
                        "steps": rec["summary"]["total_steps"],
                        "jank": rec["summary"]["total_jank_labels"],
                        "dir": str(d),
                    })
                except Exception:
                    continue
        print(json.dumps(rows, indent=2, ensure_ascii=False))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(_cli_main())
