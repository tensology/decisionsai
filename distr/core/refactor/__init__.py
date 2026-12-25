"""Performance & Refactor Engine automation primitives (Phase 5)."""
from .quality import (
    analyze_file,
    analyze_source,
    apply_unused_import_fixes,
    complexity_delta,
    duplicate_symbols,
    unused_imports,
)
from .gates import (
    evaluate_complexity_gate,
    evaluate_performance_gate,
    evaluate_quality_gate,
)
from .impacted_tests import build_dependency_graph, impacted_tests
from .flaky import load_flaky_ledger, record_test_run, flaky_tests
from .codemods import apply_tier1_plan, classify_change, plan_tier1
from .nightly import (
    NIGHTLY_FLOWS,
    bisect_regression,
    build_cleanup_ticket,
    profile_nightly,
)

__all__ = [
    "analyze_file",
    "analyze_source",
    "apply_unused_import_fixes",
    "complexity_delta",
    "duplicate_symbols",
    "unused_imports",
    "evaluate_complexity_gate",
    "evaluate_performance_gate",
    "evaluate_quality_gate",
    "build_dependency_graph",
    "impacted_tests",
    "load_flaky_ledger",
    "record_test_run",
    "flaky_tests",
    "apply_tier1_plan",
    "classify_change",
    "plan_tier1",
    "NIGHTLY_FLOWS",
    "bisect_regression",
    "build_cleanup_ticket",
    "profile_nightly",
]
