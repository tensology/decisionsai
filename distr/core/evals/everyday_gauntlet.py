"""Phase 5: Unified Everyday Gauntlet Runner (Offline DST + Personas + Corpus + Opt-In Live Model)."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import json
from pathlib import Path
from typing import Any

from distr.core.evals.dst_chaos import inject_pre_session_chaos, sample_chaos_profile
from distr.core.evals.dst_invariants import check_turn_invariants
from distr.core.evals.dst_sandbox import EverydayDSTSandbox
from distr.core.evals.everyday_personas import run_all_everyday_personas


@dataclass
class GauntletSummary:
    ok: bool
    seeds_run: int
    persona_runs: int
    corpus_runs: int
    queue_chaos_runs: int = 0
    live_model_runs: int = 0
    failures: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _run_queue_chaos_check(seed: int) -> list[dict[str, Any]]:
    """Exercise cross-process AgentJobQueue Pause/Resume/Stop/Bottom-Sort/Archive/Delete."""
    import tempfile
    from distr.core.agent.job_queue import AgentJobQueue

    failures: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix=f"gauntlet_q_{seed}_") as td:
        db = Path(td) / "q.db"
        q_agent = AgentJobQueue(db_path=db)
        q_gui = AgentJobQueue(db_path=db)
        j_tg = q_agent.track_request(f"Telegram image rework #{seed}", channel="telegram")
        j_dt = q_agent.track_request(f"Desktop routine extract #{seed}", channel="desktop")
        j_rm = q_agent.track_request(f"Remote check #{seed}", channel="remote")

        if not (q_gui.pause_job(j_tg) and q_agent.is_paused(j_tg)):
            failures.append({"stage": "queue_chaos", "seed": seed, "detail": "pause failed"})
        if not (q_gui.resume_job(j_tg) and not q_agent.is_paused(j_tg)):
            failures.append({"stage": "queue_chaos", "seed": seed, "detail": "resume failed"})
        if not (q_gui.stop_job(j_rm) and q_agent.is_stopped(j_rm)):
            failures.append({"stage": "queue_chaos", "seed": seed, "detail": "stop failed"})
        snap = q_gui.snapshot(limit=20)
        if not snap or snap[-1]["job_id"] != j_rm or snap[-1]["status"] != "stopped":
            failures.append({"stage": "queue_chaos", "seed": seed, "detail": "stopped item not sorted to bottom"})
        if not q_gui.archive_job(j_rm) or any(j["job_id"] == j_rm for j in q_gui.snapshot(limit=20)):
            failures.append({"stage": "queue_chaos", "seed": seed, "detail": "archive failed"})
        if not (q_gui.stop_job(j_dt) and q_gui.delete_job(j_dt) and q_gui.get_status(j_dt) is None):
            failures.append({"stage": "queue_chaos", "seed": seed, "detail": "delete failed"})
    return failures


def _run_chaos_seed(seed: int) -> list[dict[str, Any]]:
    profile = sample_chaos_profile(seed)
    failures: list[dict[str, Any]] = []
    with EverydayDSTSandbox(seed=seed) as sb:
        chaos = inject_pre_session_chaos(sb, profile)
        shot = sb.create_sample_image("Desktop/Screenshot 2026-12-19 at 09.42.08.png")
        sb.drop_file_on_oracle(shot, is_image=True)
        md_out = sb.downloads / f"gauntlet_routine_{seed}.md"

        t1 = sb.run_turn(
            user_prompt="Extract the routine from that screenshot into an MD table in my Downloads folder.",
            surface="desktop_voice",
            max_context_tokens=profile.voice_max_context_tokens,
            audit_delay_sec=profile.audit_stall_sec,
            planned_tools=[
                {
                    "tool_name": "call_domain_tool",
                    "arguments": {"tool_name": "vision_analyzer", "arguments": {"file_path": chaos["moved_from"]}},
                    "latency_sec": profile.vision_latency_sec,
                },
                {
                    "tool_name": "call_domain_tool",
                    "arguments": {"tool_name": "vision_analyzer", "arguments": {"file_path": str(shot)}},
                    "latency_sec": 3.0,
                },
                {
                    "tool_name": "file_operations",
                    "arguments": {
                        "operation": "create",
                        "path": str(md_out),
                        "content": "| Time | Activity |\n|---|---|\n| 06:00 | Run |\n",
                    },
                    "latency_sec": 0.3,
                },
            ],
        )
        for v in check_turn_invariants(sb, t1):
            failures.append({"stage": "dst_chaos", "seed": seed, "invariant": v.invariant, "detail": v.detail})

        t2 = sb.run_turn(
            user_prompt="Can you get me a google maps link for directions from Plumstead to Sea Point",
            surface="telegram",
        )
        for v in check_turn_invariants(sb, t2):
            failures.append({"stage": "dst_chaos", "seed": seed, "invariant": v.invariant, "detail": v.detail})
    return failures


def run_everyday_gauntlet(
    *,
    seeds: int = 20,
    specific_seed: int | None = None,
    live_model: bool = False,
    max_live_scenarios: int = 5,
) -> GauntletSummary:
    """Run the unified offline everyday gauntlet (and optional bounded live-model check)."""
    seed_list = [int(specific_seed)] if specific_seed is not None else list(range(1, max(1, int(seeds)) + 1))
    failures: list[dict[str, Any]] = []

    # 1. Seeded DST chaos runs
    for s in seed_list:
        failures.extend(_run_chaos_seed(s))

    # 2. All 6 everyday personas
    persona_seeds = seed_list[:3]
    persona_results = run_all_everyday_personas(seeds=persona_seeds)
    for r in persona_results:
        if not r.passed:
            failures.append(
                {
                    "stage": "persona",
                    "persona": r.persona,
                    "seed": r.seed,
                    "violations": [asdict(v) for v in r.violations],
                }
            )

    # 3. Everyday replay corpus count
    corpus_dir = Path(__file__).resolve().parents[3] / "tests" / "replay" / "corpus" / "everyday"
    corpus_files = (
        sorted(p for p in corpus_dir.glob("*.json") if p.name != "harvested_summary.json")
        if corpus_dir.is_dir()
        else []
    )

    # 3b. Cross-process Request Queue chaos checks (Pause/Resume/Stop/Archive/Delete)
    queue_seeds = seed_list[:5]
    for qs in queue_seeds:
        failures.extend(_run_queue_chaos_check(qs))

    # 4. Opt-in bounded live-model suite
    live_runs = 0
    if live_model:
        from distr.core.evals import run_live_llm_suite

        report = run_live_llm_suite(max_scenarios=max(1, int(max_live_scenarios)))
        live_runs = report.total
        for case in getattr(report, "results", []):
            if not getattr(case, "passed", True):
                failures.append(
                    {
                        "stage": "live_model",
                        "scenario": getattr(case, "name", "unknown"),
                        "detail": str(getattr(case, "reason", "failed")),
                    }
                )

    return GauntletSummary(
        ok=len(failures) == 0,
        seeds_run=len(seed_list),
        persona_runs=len(persona_results),
        corpus_runs=len(corpus_files),
        queue_chaos_runs=len(queue_seeds),
        live_model_runs=live_runs,
        failures=failures,
    )
