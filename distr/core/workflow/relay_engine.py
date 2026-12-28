"""3-Layer Model Relay Orchestrator & Discernment Engine (Relay Engine Phase 2).

Coordinates the cost-crushing 3-layer workflow:
- Layer 1 (Frontier Architect, ~5% tokens): produces a disjoint ``RelayPlan``
  and freezes interface contracts onto ``SwarmBlackboard``.
- Layer 2 (Cheap/Local Parallel Swarm, ~85% tokens): executes shards in
  parallel via ``run_swarm_wave`` with exclusive file leases and bounded
  cheap self-repair.
- Layer 3 (Conditional Frontier Polish & Blind Verifier, ~10% tokens):
  ``decide_polish_policy`` decides whether to skip polish (high-trust routine
  backend), run Visual & Taste Polish (UI/CSS/templates), or run Adversarial
  Security/Logic Polish (auth/billing/migrations), with a Diminishing-Returns
  Stopper halting immediately once a pass finds zero material defects.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

from distr.core.trust.relay_learning import LearningScope
from distr.core.workflow.swarm_merge import merge_and_verify_worktrees
from distr.core.workflow.swarm_runtime import FileLeaseTable, SwarmBlackboard, run_swarm_wave

_UI_EXTENSIONS = (".html", ".htm", ".css", ".scss", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".vue", ".svelte")
_UI_PATH_MARKERS = ("/templates/", "/static/", "/gui/", "/components/", "/pages/", "/styles/")
_SENSITIVE_MARKERS = (
    "auth",
    "billing",
    "payment",
    "stripe",
    "migration",
    "permission",
    "security",
    "secret",
    "token",
    "deploy",
    "policy",
    "credential",
    "keychain",
)


@dataclass
class RelayShard:
    worker_id: str
    role: str
    task: str
    owned_paths: tuple[str, ...] = ()
    complexity_kind: str = "scaffold"  # scaffold | logic | critical
    model_tier: str = "local_fast"     # local_fast | mid | frontier
    interface_contract: str = ""
    acceptance_checks: tuple[str, ...] = ()
    operation: str = ""

    def to_wave_dict(self) -> dict[str, Any]:
        return {
            "worker_id": self.worker_id,
            "role": self.role,
            "task": self.task,
            "owned_paths": list(self.owned_paths),
            "complexity_kind": self.complexity_kind,
            "model_tier": self.model_tier,
            "interface_contract": self.interface_contract,
            "acceptance_checks": list(self.acceptance_checks),
            "operation": self.operation or self.complexity_kind,
        }


@dataclass
class RelayPlan:
    ticket_id: str
    project_key: str
    original_request: str
    shards: list[RelayShard] = field(default_factory=list)
    frozen_contracts: str = ""
    acceptance_checks: list[str] = field(default_factory=list)
    needs_clarification: bool = False
    clarification_question: str = ""
    is_sensitive: bool = False
    tokens_used: int = 0


def decide_polish_policy(
    touched_files: Sequence[str],
    *,
    trust_profile: dict[str, Any] | None = None,
    blind_verdict: str = "unbroken",
    is_sensitive: bool = False,
) -> dict[str, Any]:
    """Discernment Engine: decide whether to skip polish, run visual polish, or security polish."""
    norm_files = [str(f or "").strip().replace("\\", "/").lower() for f in touched_files if str(f or "").strip()]
    profile = trust_profile if isinstance(trust_profile, dict) else {}
    score = int(profile.get("score") or 50)
    autonomy_mode = str(profile.get("autonomy_mode") or "strict").strip().lower()

    sensitive_hit = bool(is_sensitive) or any(
        marker in path for path in norm_files for marker in _SENSITIVE_MARKERS
    )
    ui_hit = any(
        path.endswith(_UI_EXTENSIONS) or any(marker in f"/{path}" for marker in _UI_PATH_MARKERS)
        for path in norm_files
    )
    if sensitive_hit or str(blind_verdict or "").lower() == "broken":
        return {
            "policy": "security_polish",
            "reviews": ["security", "visual"] if ui_hit else ["security"],
            "should_polish": True,
            "max_passes": 2,
            "reason": "Sensitive domain or broken blind verdict requires adversarial frontier polish.",
        }

    if ui_hit:
        return {
            "policy": "visual_polish",
            "reviews": ["visual"],
            "should_polish": True,
            "max_passes": 2,
            "reason": "User-facing UI/CSS/template changes warrant a visual and taste polish pass.",
        }

    if autonomy_mode == "streamlined" and score >= 90 and str(blind_verdict or "").lower() == "unbroken":
        return {
            "policy": "skip",
            "reviews": [],
            "should_polish": False,
            "max_passes": 0,
            "reason": f"High earned autonomy ({score}) + clean backend diff; skipping frontier polish.",
        }

    return {
        "policy": "light_review",
        "reviews": [],
        "should_polish": True,
        "max_passes": 1,
        "reason": "Standard backend diff under strict autonomy gets one lightweight review pass.",
    }


def run_relay_pipeline(
    *,
    chat_id: int,
    plan: RelayPlan | None = None,
    architect_fn: Callable[[], RelayPlan] | None = None,
    builder_fn: Callable[[dict[str, Any], int], dict[str, Any]],
    polish_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    repo_root: str | Path | None = None,
    test_cmd: Sequence[str] | None = None,
    trust_profile: dict[str, Any] | None = None,
    max_builder_retries: int = 2,
    blackboard: SwarmBlackboard | None = None,
    lease_table: FileLeaseTable | None = None,
) -> dict[str, Any]:
    """Execute the full 3-Layer Model Relay pipeline with discernment and diminishing-returns stopping."""
    # Layer 1: Architect
    resolved_plan = plan
    if resolved_plan is None:
        if architect_fn is None:
            raise ValueError("Either plan or architect_fn must be provided.")
        resolved_plan = architect_fn()

    tokens_by_layer = {"layer1_architect": int(resolved_plan.tokens_used or 0), "layer2_swarm": 0, "layer3_polish": 0}

    # Pre-flight Ambiguity Gate: stop at t=0 before burning swarm tokens
    if resolved_plan.needs_clarification:
        return {
            "ok": False,
            "status": "needs_clarification",
            "clarification_question": resolved_plan.clarification_question,
            "tokens_by_layer": tokens_by_layer,
            "polish_passes": 0,
        }

    if blackboard is not None and resolved_plan.frozen_contracts:
        blackboard.post(
            chat_id,
            "architect",
            "contract",
            resolved_plan.frozen_contracts,
            metadata={"ticket_id": resolved_plan.ticket_id, "shards": len(resolved_plan.shards)},
        )

    # Layer 2: Parallel Swarm Builders with bounded cheap self-repair
    def _builder_with_repair(shard: dict[str, Any]) -> dict[str, Any]:
        last_res: dict[str, Any] = {"ok": False, "error": "no_attempt"}
        total_toks = 0
        for attempt in range(1, max(1, int(max_builder_retries)) + 1):
            last_res = dict(builder_fn(shard, attempt) or {})
            total_toks += int(last_res.get("tokens_used") or 0)
            if last_res.get("ok"):
                break
        last_res["tokens_used"] = total_toks
        return last_res

    wave = run_swarm_wave(
        chat_id,
        [s.to_wave_dict() for s in resolved_plan.shards],
        runner=_builder_with_repair,
        blackboard=blackboard,
        lease_table=lease_table,
    )
    for r in wave.get("results") or ():
        tokens_by_layer["layer2_swarm"] += int(r.get("tokens_used") or 0)

    if not wave.get("all_passed"):
        return {
            "ok": False,
            "status": "lease_conflict" if wave.get("conflicts") else "layer2_failed",
            "wave": wave,
            "tokens_by_layer": tokens_by_layer,
            "polish_passes": 0,
        }

    # Collect touched files + optional Atomic Merge Arbiter for git worktrees
    worktrees = [r["worktree_path"] for r in wave["results"] if r.get("worktree_path")]
    merge_res: dict[str, Any] | None = None
    touched_files: list[str] = []
    blind_verdict = "unbroken"

    if worktrees and repo_root is not None:
        merge_res = merge_and_verify_worktrees(
            repo_root,
            worktrees,
            apply_to_repo=False,
            original_request=resolved_plan.original_request,
            test_cmd=test_cmd,
            blackboard=blackboard,
            chat_id=chat_id,
        )
        touched_files = list(merge_res.get("touched_files") or ())
        if not merge_res.get("ok"):
            blind_verdict = (merge_res.get("blind_verdict") or {}).get("verdict") or "broken"
            return {
                "ok": False,
                "status": str(merge_res.get("status") or "merge_failed"),
                "wave": wave,
                "merge": merge_res,
                "tokens_by_layer": tokens_by_layer,
                "polish_passes": 0,
            }
    else:
        for shard in resolved_plan.shards:
            touched_files.extend(shard.owned_paths)

    # Layer 3: Discernment Engine + Conditional Polish with Diminishing-Returns Stopper
    policy_decision = decide_polish_policy(
        touched_files,
        trust_profile=trust_profile,
        blind_verdict=blind_verdict,
        is_sensitive=resolved_plan.is_sensitive,
    )

    polish_history: list[dict[str, Any]] = []
    if policy_decision["should_polish"] and callable(polish_fn):
        for pass_num in range(1, int(policy_decision["max_passes"]) + 1):
            p_res = dict(
                polish_fn({
                    "pass_index": pass_num,
                    "policy": policy_decision["policy"],
                    "touched_files": touched_files,
                    "plan": resolved_plan,
                })
                or {}
            )
            tokens_by_layer["layer3_polish"] += int(p_res.get("tokens_used") or 0)
            polish_history.append(p_res)
            # Diminishing-Returns Stopper: halt immediately when zero material findings remain
            if int(p_res.get("material_findings") or 0) == 0:
                break

    return {
        "ok": True,
        "status": "completed",
        "wave": wave,
        "merge": merge_res,
        "touched_files": sorted(set(touched_files)),
        "polish_policy": policy_decision,
        "polish_passes": len(polish_history),
        "polish_history": polish_history,
        "tokens_by_layer": tokens_by_layer,
    }


@dataclass(frozen=True)
class ComparisonPolicy:
    """Approved experiment. Each option pins strategy, planner model and builder model."""
    category: str
    trigger: str
    question: str
    baseline: str
    options: tuple[tuple[str, str, str], ...]
    cap_microusd: int
    expected_value_microusd: int
    weights: tuple[int, int, int]  # performance, maintenance, settled micro-USD
    parallelism: int = 1
    retention_seconds: int = 86400
    evidence_digest: str = ""


@dataclass(frozen=True)
class AdaptivePolicy:
    """Frozen coordinator choices. Escalation models are never primary routes."""
    account: str
    cap_microusd: int
    verification_microusd: int
    destinations: tuple[str, ...]
    primary_models: tuple[str, ...]
    escalation_models: tuple[str, ...] = ()
    refinement_models: tuple[str, ...] = ()
    verification_suite: str = ""
    comparison: ComparisonPolicy | None = None
    learning: LearningScope | None = None


def relay_approval(plan: RelayPlan, policy: AdaptivePolicy) -> str:
    """Bind a reviewed, precompiled plan and spending authority to a queued ticket."""
    import hashlib
    import json
    from dataclasses import asdict

    settings = asdict(policy)
    if policy.learning is None:
        settings.pop("learning")
    if policy.comparison is None:
        settings.pop("comparison")
    data = json.dumps([asdict(plan), settings], sort_keys=True, allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def run_adaptive_relay(*, chat_id, scheduler, token, plan: RelayPlan, policy: AdaptivePolicy,
                       routes, cancelled=None, trust_profile=None, comparison_context=None):
    """Opt-in Phase 3 entry. Only a Phase 4 verifier can accept the staged result."""
    from .adaptive_relay import AdaptiveRun

    args = (chat_id, scheduler, token, plan, policy, routes, cancelled, trust_profile)
    if policy.comparison is not None:
        from .strategy_comparison import ComparisonRun
        run = ComparisonRun(*args, **(comparison_context or {}))
    else:
        run = AdaptiveRun(*args)
    if policy.learning is None:
        return run.run()

    from distr.core.trust.earned_autonomy import EarnedAutonomyStore
    with EarnedAutonomyStore(scheduler.db_path) as ledger:
        run.learned = ledger.start_run(run)
        report = run.run()
        ledger.end_run(run.attempt, report["status"])
        report["policy_version"] = run.learned["version"]
        return report
