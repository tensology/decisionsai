"""Recursive Self-Improvement (RSI) spine for DecisionsAI."""

from distr.core.rsi.miner import (
    DEFAULT_BENCHMARKS_DIR,
    DEFAULT_DB_PATH,
    DEFAULT_LOG_PATH,
    DEFAULT_RSI_DIR,
    export_mined_benchmarks,
    mine_friction_clusters,
    mine_tool_friction_from_log,
    mine_workflow_friction_from_db,
)
from distr.core.rsi.approval import (
    discard_packet,
    enroll_approved_packet,
    list_pending_packets,
    show_packet,
)
from distr.core.rsi.chat_miner import mine_chat_friction_from_db
from distr.core.rsi.gate import (
    DEFAULT_MIN_REDUCTION_PCT,
    DEFAULT_VERDICTS_DIR,
    evaluate_rsi_gate,
    save_verdict,
)
from distr.core.rsi.loop import (
    DEFAULT_MAX_BENCHMARKS_PER_RUN,
    make_live_mempalace_writer,
    resolve_target_files_for_benchmark,
    run_rsi_loop,
)
from distr.core.rsi.meta import (
    DEFAULT_STRATEGY_LEDGER_PATH,
    rank_and_prune_strategies,
    record_strategy_outcome,
    score_strategies,
)
from distr.core.rsi.proposer import (
    DEFAULT_PROPOSALS_DIR,
    apply_patch_file,
    is_protected_path,
    isolated_experiment_worktree,
    run_rsi_proposal,
)
from distr.core.rsi.red_green import verify_red_green_in_worktree
from distr.core.rsi.replay import (
    register_replay_scenario,
    replay_benchmark_in_repo,
    replay_benchmarks_in_repo,
)
from distr.core.rsi.scheduler import (
    DEFAULT_LOCK_FILE,
    DEFAULT_WATCH_FILE,
    enroll_merged_commit,
    is_within_nightly_window,
    load_active_watch_records,
    run_scheduled_rsi_pass,
)
from distr.core.rsi.scorecard import (
    DEFAULT_SCORECARDS_DIR,
    check_code_ratchet,
    compare_scorecards,
    compute_scorecard,
    load_benchmarks,
    save_scorecard,
)
from distr.core.rsi.synthesizer import (
    ALLOWED_RSI_MODELS,
    PRIMARY_RSI_MODEL,
    synthesize_rsi_proposal,
    validate_rsi_model,
)
from distr.core.rsi.tournament import (
    DEFAULT_STRATEGIES,
    count_diff_lines_added,
    pareto_efficiency_score,
    run_hypothesis_tournament,
)
from distr.core.rsi.watchdog import (
    DEFAULT_NEGATIVE_MEMORY_PATH,
    DEFAULT_PACKETS_DIR,
    build_approval_packet,
    check_post_merge_drift,
    fingerprint_diff,
    is_known_negative_pattern,
)

__all__ = [
    "DEFAULT_RSI_DIR",
    "DEFAULT_BENCHMARKS_DIR",
    "DEFAULT_SCORECARDS_DIR",
    "DEFAULT_PROPOSALS_DIR",
    "DEFAULT_VERDICTS_DIR",
    "DEFAULT_PACKETS_DIR",
    "DEFAULT_NEGATIVE_MEMORY_PATH",
    "DEFAULT_LOG_PATH",
    "DEFAULT_DB_PATH",
    "mine_tool_friction_from_log",
    "mine_workflow_friction_from_db",
    "mine_chat_friction_from_db",
    "mine_friction_clusters",
    "export_mined_benchmarks",
    "check_code_ratchet",
    "load_benchmarks",
    "compute_scorecard",
    "compare_scorecards",
    "save_scorecard",
    "is_protected_path",
    "isolated_experiment_worktree",
    "apply_patch_file",
    "run_rsi_proposal",
    "DEFAULT_MIN_REDUCTION_PCT",
    "evaluate_rsi_gate",
    "save_verdict",
    "fingerprint_diff",
    "build_approval_packet",
    "is_known_negative_pattern",
    "check_post_merge_drift",
    "register_replay_scenario",
    "replay_benchmark_in_repo",
    "replay_benchmarks_in_repo",
    "verify_red_green_in_worktree",
    "ALLOWED_RSI_MODELS",
    "PRIMARY_RSI_MODEL",
    "validate_rsi_model",
    "synthesize_rsi_proposal",
    "DEFAULT_STRATEGIES",
    "count_diff_lines_added",
    "pareto_efficiency_score",
    "run_hypothesis_tournament",
    "DEFAULT_MAX_BENCHMARKS_PER_RUN",
    "resolve_target_files_for_benchmark",
    "make_live_mempalace_writer",
    "run_rsi_loop",
    "DEFAULT_STRATEGY_LEDGER_PATH",
    "record_strategy_outcome",
    "score_strategies",
    "rank_and_prune_strategies",
    "DEFAULT_WATCH_FILE",
    "DEFAULT_LOCK_FILE",
    "is_within_nightly_window",
    "enroll_merged_commit",
    "load_active_watch_records",
    "run_scheduled_rsi_pass",
    "list_pending_packets",
    "show_packet",
    "discard_packet",
    "enroll_approved_packet",
]
