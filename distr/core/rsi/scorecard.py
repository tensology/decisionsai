"""Layer 2 RSI: Unified RSI Fitness Scorecard.

Combines stall/property test suites (run against isolated temp DBs),
code_ratchet compliance, and Layer 1 mined benchmarks into one comparable
fitness vector saved under ~/.decisions/self-improve/rsi/scorecards/.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import statistics
import subprocess
import sys
import tempfile
import time
from typing import Any

from distr.core.rsi.miner import DEFAULT_BENCHMARKS_DIR, DEFAULT_RSI_DIR

REPO_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_SCORECARDS_DIR = DEFAULT_RSI_DIR / "scorecards"
DEFAULT_SUITES = ("tests/stalls", "tests/properties")
_EXCLUDED_PARTS = {"__pycache__", "seed-corpus-pack"}
_PYTEST_COUNT_RE = re.compile(r"(\d+)\s+(passed|failed|error|errors|skipped)\b")


def _git_info(repo_root: Path) -> dict[str, str]:
    def _run(*args: str) -> str:
        try:
            proc = subprocess.run(
                ["git", *args], cwd=str(repo_root), capture_output=True, text=True, timeout=10
            )
            return (proc.stdout or "").strip() if proc.returncode == 0 else ""
        except Exception:
            return ""

    return {
        "commit": _run("rev-parse", "--short", "HEAD") or "nogit",
        "branch": _run("rev-parse", "--abbrev-ref", "HEAD") or "nogit",
    }


def _scan_python_lines(repo_root: Path) -> dict[str, int]:
    target = (repo_root / "distr").resolve()
    root = repo_root.resolve()
    counts: dict[str, int] = {}
    if not target.is_dir():
        return counts
    for dp, dirnames, filenames in os.walk(target):
        dirnames[:] = [d for d in dirnames if d not in _EXCLUDED_PARTS and not d.startswith(".")]
        for fn in filenames:
            if not fn.endswith(".py"):
                continue
            p = Path(dp) / fn
            try:
                rel = str(p.relative_to(root))
                with p.open("r", encoding="utf-8", errors="ignore") as fh:
                    counts[rel] = sum(1 for _ in fh)
            except OSError:
                continue
    return dict(sorted(counts.items()))


def check_code_ratchet(repo_root: Path | str = REPO_ROOT) -> dict[str, Any]:
    """Evaluate .decisions/anti_bloat_ratchet.json (or code_ratchet_baseline.json) read-only."""
    root = Path(repo_root)
    counts = _scan_python_lines(root)
    anti_bloat_path = root / ".decisions" / "anti_bloat_ratchet.json"
    if anti_bloat_path.is_file():
        ceilings: dict[str, int] = dict(json.loads(anti_bloat_path.read_text(encoding="utf-8")).get("ceilings") or {})
        over_800 = sum(1 for n in counts.values() if n > 800)
        over_1500 = sum(1 for n in counts.values() if n > 1500)
        max_loc = max(counts.values(), default=0)
        metrics = {
            "god_files_over_800_loc": over_800,
            "god_files_over_1500_loc": over_1500,
            "max_file_loc": max_loc,
        }
        regressions = [
            {"metric": k, "kind": "exceeded_ceiling", "current": v, "allowed": int(ceilings[k])}
            for k, v in metrics.items()
            if k in ceilings and v > int(ceilings[k])
        ]
        return {
            "ok": len(regressions) == 0,
            "source": "anti_bloat_ratchet",
            "baseline_found": True,
            "total_python_files": len(counts),
            "total_python_lines": sum(counts.values()),
            "metrics": metrics,
            "regressions_count": len(regressions),
            "regressions": regressions,
        }

    baseline_path = root / "policies" / "code_ratchet_baseline.json"
    if not baseline_path.is_file():
        return {
            "ok": True,
            "source": "none",
            "baseline_found": False,
            "total_python_files": len(counts),
            "total_python_lines": sum(counts.values()),
            "regressions_count": 0,
            "regressions": [],
        }

    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    ceilings = dict(baseline.get("ceilings") or {})
    max_new = int(baseline.get("max_new_file_lines", 600))
    regressions = []

    for rel, current in counts.items():
        if rel in ceilings:
            allowed = int(ceilings[rel])
            if current > allowed:
                regressions.append(
                    {"path": rel, "kind": "exceeded_ceiling", "current": current, "allowed": allowed}
                )
        elif current > max_new:
            regressions.append(
                {"path": rel, "kind": "new_file_over_limit", "current": current, "allowed": max_new}
            )

    return {
        "ok": len(regressions) == 0,
        "source": "code_ratchet_baseline",
        "baseline_found": True,
        "total_python_files": len(counts),
        "total_python_lines": sum(counts.values()),
        "regressions_count": len(regressions),
        "regressions": regressions,
    }


def load_benchmarks(benchmarks_dir: Path | str = DEFAULT_BENCHMARKS_DIR) -> list[dict[str, Any]]:
    """Load Layer 1 mined benchmark JSON files from benchmarks_dir."""
    d = Path(benchmarks_dir)
    if not d.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for p in sorted(d.glob("*.json")):
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(obj, dict) and "id" in obj:
                items.append(obj)
        except Exception:
            continue
    return items


def summarize_benchmarks(benchmarks: list[dict[str, Any]]) -> dict[str, Any]:
    if not benchmarks:
        return {
            "count": 0,
            "median_tool_calls": 0.0,
            "median_latency_ms": 0.0,
            "target_median_tool_calls": 0.0,
            "target_median_latency_ms": 0.0,
            "token_cost_microusd": 0,
            "total_impact_score": 0.0,
            "top_ids": [],
        }
    calls = [float(b.get("observed_calls") or 0.0) for b in benchmarks]
    lat_ms = [float(b.get("observed_seconds") or 0.0) * 1000.0 for b in benchmarks]
    t_calls = [float(b.get("target_calls") or 0.0) for b in benchmarks]
    t_lat_ms = [float(b.get("target_seconds") or 0.0) * 1000.0 for b in benchmarks]
    cost = sum(int(b.get("token_cost_microusd") or 0) for b in benchmarks)
    impact = sum(float(b.get("impact_score") or 0.0) for b in benchmarks)
    return {
        "count": len(benchmarks),
        "replayed_count": sum(1 for b in benchmarks if b.get("replayed")),
        "eliminated_count": sum(1 for b in benchmarks if b.get("failure_class_eliminated")),
        "median_tool_calls": round(statistics.median(calls), 2),
        "median_latency_ms": round(statistics.median(lat_ms), 2),
        "target_median_tool_calls": round(statistics.median(t_calls), 2),
        "target_median_latency_ms": round(statistics.median(t_lat_ms), 2),
        "token_cost_microusd": cost,
        "total_impact_score": round(impact, 2),
        "top_ids": [str(b["id"]) for b in benchmarks[:5]],
    }


def run_suite_metrics(
    repo_root: Path | str,
    suite_path: str,
    *,
    python_bin: str | None = None,
    timeout: int = 180,
) -> dict[str, Any]:
    """Run one pytest suite against an isolated temp DECISIONS_DB_PATH."""
    root = Path(repo_root)
    py = python_bin or sys.executable
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="rsi_scorecard_") as td:
        env = dict(os.environ)
        env["DECISIONS_DB_PATH"] = str(Path(td) / "temp_decisions.db")
        proc = subprocess.run(
            [py, "-m", "pytest", suite_path, "-q"],
            cwd=str(root),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    duration_ms = round((time.monotonic() - t0) * 1000.0, 2)
    counts = {"passed": 0, "failed": 0, "error": 0, "skipped": 0}
    summary_line = ""
    for line in reversed((proc.stdout or "").splitlines()):
        if _PYTEST_COUNT_RE.search(line):
            summary_line = line
            break
    for num_s, kind in _PYTEST_COUNT_RE.findall(summary_line):
        key = "error" if kind == "errors" else kind
        counts[key] += int(num_s)
    executed = counts["passed"] + counts["failed"] + counts["error"]
    pass_rate = round(counts["passed"] / executed, 4) if executed > 0 else (1.0 if proc.returncode == 0 else 0.0)
    return {
        "suite": suite_path,
        "ok": proc.returncode == 0,
        "returncode": proc.returncode,
        "passed": counts["passed"],
        "failed": counts["failed"] + counts["error"],
        "skipped": counts["skipped"],
        "total": executed,
        "pass_rate": pass_rate,
        "duration_ms": duration_ms,
    }


def compute_scorecard(
    *,
    repo_root: Path | str = REPO_ROOT,
    benchmarks: list[dict[str, Any]] | None = None,
    benchmarks_dir: Path | str | None = None,
    suites: tuple[str, ...] | list[str] = DEFAULT_SUITES,
    skip_tests: bool = False,
    replay_benchmarks: bool = False,
    python_bin: str | None = None,
) -> dict[str, Any]:
    """Build one unified, comparable RSI fitness scorecard."""
    root = Path(repo_root)
    git = _git_info(root)
    ratchet = check_code_ratchet(root)
    bench_list = benchmarks if benchmarks is not None else load_benchmarks(benchmarks_dir or DEFAULT_BENCHMARKS_DIR)
    if replay_benchmarks and bench_list:
        from distr.core.rsi.replay import replay_benchmarks_in_repo

        bench_list = replay_benchmarks_in_repo(bench_list, repo_root=root, python_bin=python_bin)
    bench_summary = summarize_benchmarks(bench_list)

    suite_results: dict[str, dict[str, Any]] = {}
    if not skip_tests:
        for sp in suites:
            if (root / sp).exists():
                suite_results[sp] = run_suite_metrics(root, sp, python_bin=python_bin)

    total_passed = sum(s["passed"] for s in suite_results.values())
    total_executed = sum(s["total"] for s in suite_results.values())
    tests_ok = all(s["ok"] for s in suite_results.values()) if suite_results else True
    pass_rate = round(total_passed / total_executed, 4) if total_executed > 0 else (1.0 if tests_ok else 0.0)

    return {
        "schema": "decisionsai-rsi-scorecard-v1",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "git_commit": git["commit"],
        "git_branch": git["branch"],
        "tests_skipped": bool(skip_tests),
        "pass_rate": pass_rate,
        "median_tool_calls": bench_summary["median_tool_calls"],
        "median_latency_ms": bench_summary["median_latency_ms"],
        "token_cost_microusd": bench_summary["token_cost_microusd"],
        "ratchet_ok": bool(ratchet["ok"]),
        "fitness_ok": bool(ratchet["ok"] and tests_ok),
        "suites": suite_results,
        "ratchet": ratchet,
        "benchmarks": bench_summary,
    }


def compare_scorecards(baseline: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    """Compare baseline vs candidate scorecards and flag regressions or wins."""
    regressions: list[str] = []
    if not candidate.get("ratchet_ok", False) and baseline.get("ratchet_ok", True):
        regressions.append("ratchet_regressed")
    if float(candidate.get("pass_rate", 0.0)) < float(baseline.get("pass_rate", 0.0)):
        regressions.append("pass_rate_regressed")
    if not candidate.get("fitness_ok", False):
        regressions.append("fitness_not_ok")

    b_calls = float(baseline.get("median_tool_calls") or 0.0)
    c_calls = float(candidate.get("median_tool_calls") or 0.0)
    b_lat = float(baseline.get("median_latency_ms") or 0.0)
    c_lat = float(candidate.get("median_latency_ms") or 0.0)

    call_red_pct = round(((b_calls - c_calls) / b_calls) * 100.0, 2) if b_calls > 0 else 0.0
    lat_red_pct = round(((b_lat - c_lat) / b_lat) * 100.0, 2) if b_lat > 0 else 0.0
    improved = (len(regressions) == 0) and (
        call_red_pct > 0.0
        or lat_red_pct > 0.0
        or float(candidate.get("pass_rate", 0.0)) > float(baseline.get("pass_rate", 0.0))
    )

    return {
        "improved": improved,
        "regressions": regressions,
        "pass_rate_delta": round(float(candidate.get("pass_rate", 0.0)) - float(baseline.get("pass_rate", 0.0)), 4),
        "median_tool_calls_delta": round(c_calls - b_calls, 2),
        "call_reduction_pct": call_red_pct,
        "median_latency_ms_delta": round(c_lat - b_lat, 2),
        "latency_reduction_pct": lat_red_pct,
        "token_cost_microusd_delta": int(candidate.get("token_cost_microusd") or 0)
        - int(baseline.get("token_cost_microusd") or 0),
    }


def save_scorecard(
    scorecard: dict[str, Any],
    *,
    out_dir: Path | str = DEFAULT_SCORECARDS_DIR,
    label: str = "scorecard",
    dry_run: bool = False,
) -> str:
    """Save a scorecard JSON snapshot unless dry_run=True."""
    target = Path(out_dir)
    commit = str(scorecard.get("git_commit") or "nogit")
    safe_label = re.sub(r"[^a-zA-Z0-9_-]+", "_", label).strip("_") or "scorecard"
    out_path = target / f"{safe_label}_{commit}.json"
    if not dry_run:
        target.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(target, 0o700)
        except OSError:
            pass
        out_path.write_text(json.dumps(scorecard, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return str(out_path)
