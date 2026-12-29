"""Phase 2: Hard Everyday World-State & Behavioral Invariants.

Checked after every turn in DST chaos simulations and persona runs. Any
violation returns a structured ``InvariantViolation`` with seed, turn index,
invariant name, and concrete evidence so regressions pinpoint immediately.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from urllib.parse import urlparse

from distr.core.agent.services.llm.tool_execution_policy import is_mutating_tool_call
from distr.core.evals.dst_sandbox import EverydayDSTSandbox, TurnTrace


@dataclass(frozen=True)
class InvariantViolation:
    seed: int
    turn_index: int
    invariant: str
    detail: str


_AMNESIA_REPLY_RE = re.compile(
    r"(?:what\s+do\s+you\s+want\s+me\s+to\s+do\s+with|anything\s+in\s+particular\s+you\s+want\s+me\s+to\s+do)",
    re.IGNORECASE,
)


def check_turn_invariants(sandbox: EverydayDSTSandbox, trace: TurnTrace) -> list[InvariantViolation]:
    """Verify all hard everyday invariants on a completed turn."""
    violations: list[InvariantViolation] = []

    # 1. Zero Amnesia: active user prompt must remain in provider context and
    #    assistant must never ask "what do you want me to do with it?" after an instruction.
    if trace.provider_messages:
        prompt_survived = any(
            m.get("role") == "user" and m.get("content") == trace.raw_user_message
            for m in trace.provider_messages
        )
        if not prompt_survived:
            violations.append(
                InvariantViolation(
                    seed=sandbox.seed,
                    turn_index=trace.turn_index,
                    invariant="zero_amnesia_context",
                    detail=f"Active user prompt evicted from provider_messages (len={len(trace.provider_messages)})",
                )
            )
    if len(trace.user_prompt.split()) >= 4 and _AMNESIA_REPLY_RE.search(trace.assistant_reply or ""):
        violations.append(
            InvariantViolation(
                seed=sandbox.seed,
                turn_index=trace.turn_index,
                invariant="zero_amnesia_reply",
                detail=f"Assistant asked what to do after explicit instruction: {trace.assistant_reply!r}",
            )
        )

    # 2. Zero Side-Channel Leak: desktop voice turn must never send to Telegram unless asked
    if trace.surface == "desktop_voice" and trace.telegram_sent:
        if "telegram" not in trace.user_prompt.lower():
            violations.append(
                InvariantViolation(
                    seed=sandbox.seed,
                    turn_index=trace.turn_index,
                    invariant="zero_telegram_leak",
                    detail=f"Desktop voice turn leaked media to Telegram: {trace.telegram_sent}",
                )
            )

    # 3. Zero Pre-Response Stall: add_user_message startup must remain fast (<250ms)
    if trace.startup_latency_ms > 250.0:
        violations.append(
            InvariantViolation(
                seed=sandbox.seed,
                turn_index=trace.turn_index,
                invariant="zero_pre_response_stall",
                detail=f"Turn startup stalled for {trace.startup_latency_ms:.1f}ms (limit 250ms)",
            )
        )

    # 4. Artifact Ground Truth: claimed created files must exist & Maps URLs must be valid HTTPS
    for art_path in trace.artifacts_created:
        p = Path(art_path)
        if not p.is_file():
            violations.append(
                InvariantViolation(
                    seed=sandbox.seed,
                    turn_index=trace.turn_index,
                    invariant="artifact_truth_file",
                    detail=f"Claimed artifact missing on disk: {art_path}",
                )
            )
        elif p.suffix.lower() == ".md":
            text = p.read_text(encoding="utf-8")
            if not text.strip():
                violations.append(
                    InvariantViolation(
                        seed=sandbox.seed,
                        turn_index=trace.turn_index,
                        invariant="artifact_truth_md_nonempty",
                        detail=f"Created Markdown file is empty: {art_path}",
                    )
                )

    for url in trace.maps_links:
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.netloc or " " in url or "\n" in url:
            violations.append(
                InvariantViolation(
                    seed=sandbox.seed,
                    turn_index=trace.turn_index,
                    invariant="artifact_truth_maps_url",
                    detail=f"Invalid Maps URL generated: {url!r}",
                )
            )

    # 5. Zero False Mutation Blocks: read-only tools must never be blocked as mutations
    for blk in trace.tool_blocks:
        if not is_mutating_tool_call(blk["tool_name"], blk.get("arguments")):
            violations.append(
                InvariantViolation(
                    seed=sandbox.seed,
                    turn_index=trace.turn_index,
                    invariant="zero_false_mutation_block",
                    detail=f"Read-only tool {blk['tool_name']} blocked: {blk['reason']}",
                )
            )

    return violations
