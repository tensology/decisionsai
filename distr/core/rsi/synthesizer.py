"""Phase 2 R2 RSI: Autonomous Patch Synthesizer.

Synthesizes minimal, targeted patches inside an isolated detached worktree using
strictly allowlisted models (DeepSeek V4.1 Flash first, escalating to Gemini Neon
on repair; never local qwen), injects redacted negative memory, enforces
protected-path guardrails, and performs bounded self-repair on failure.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
from typing import Any, Callable

from distr.core.mempalace.selfimprove.redact import redact
from distr.core.rsi.proposer import (
    DEFAULT_PROPOSALS_DIR,
    _collect_worktree_changes,
    is_protected_path,
    isolated_experiment_worktree,
)
from distr.core.rsi.scorecard import DEFAULT_SUITES, REPO_ROOT, compare_scorecards, compute_scorecard
from distr.core.rsi.watchdog import DEFAULT_NEGATIVE_MEMORY_PATH

PRIMARY_RSI_MODEL = "deepseek/deepseek-v4.1-flash-1214"
ESCALATION_RSI_MODEL = "google/gemini-3-flash-preview"
ALLOWED_RSI_MODELS = frozenset({
    "deepseek/deepseek-v4.1-flash-1214",
    "gemini-neon",
    "google/gemini-3-flash-preview",
    "google/gemini-2.5-pro",
    "google/gemini-neon",
})
DEFAULT_MAX_REPAIR_ROUNDS = 3
DEFAULT_MAX_LLM_CALLS = 4

LLMCallable = Callable[[str, str], tuple[str, str]]
_FENCE_RE = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


def validate_rsi_model(model: str) -> str:
    """Enforce the Flash / Gemini Neon allowlist; never allow local qwen."""
    clean = str(model or "").strip()
    if "qwen" in clean.lower() or clean not in ALLOWED_RSI_MODELS:
        raise ValueError(f"Model {clean!r} is not on the RSI allowlist: {sorted(ALLOWED_RSI_MODELS)}")
    return clean


def _default_llm_call(prompt: str, model: str) -> tuple[str, str]:
    validate_rsi_model(model)
    from distr.core.mempalace.selfimprove import llm

    return llm.complete(prompt, models=[model], max_tokens=8192)


def _load_negative_notes(benchmark_id: str, neg_path: Path | str) -> list[str]:
    p = Path(neg_path)
    if not p.is_file():
        return []
    notes: list[str] = []
    for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except Exception:
            continue
        if rec.get("benchmark_id") == benchmark_id and rec.get("summary"):
            notes.append(redact(str(rec["summary"])))
    return notes[-5:]


def build_synthesis_prompt(
    *,
    benchmark: dict[str, Any],
    repo_root: Path,
    target_files: list[str],
    strategy_id: str,
    strategy_instruction: str,
    negative_notes: list[str],
    previous_error: str = "",
) -> str:
    """Build a strictly redacted, bounded synthesis prompt."""
    safe_bench = {k: redact(str(v)) if isinstance(v, str) else v for k, v in benchmark.items()}
    file_blocks: list[str] = []
    for rel in target_files:
        if is_protected_path(rel):
            continue
        fp = (repo_root / rel).resolve()
        if fp.is_file():
            snippet = redact(fp.read_text(encoding="utf-8", errors="replace")[:6000])
            file_blocks.append(f"### FILE: {rel}\n```python\n{snippet}\n```")

    parts = [
        "You are DecisionsAI's RSI patch synthesizer. Return ONLY a JSON object:",
        '{"edits": [{"path": "relative/path.py", "target": "exact substring", "replacement": "new text"}]}',
        f"Strategy: {strategy_id} ({strategy_instruction or 'minimal surgical fix'})",
        f"Benchmark:\n{json.dumps(safe_bench, indent=2, sort_keys=True)}",
    ]
    if negative_notes:
        parts.append("Known failed patterns to AVOID:\n" + "\n".join(f"- {n}" for n in negative_notes))
    if previous_error:
        parts.append(f"Previous attempt failed with:\n{redact(previous_error)[:800]}\nFix this cleanly.")
    parts.extend(file_blocks)
    return "\n\n".join(parts)


def parse_synthesis_payload(raw_text: str) -> tuple[list[dict[str, str]], str | None, str | None]:
    """Extract (edits, optional test_file, optional test_content) from raw LLM output."""
    text = (raw_text or "").strip()
    m = _FENCE_RE.search(text)
    candidate = m.group(1) if m else text
    data = json.loads(candidate)
    edits = data.get("edits") if isinstance(data, dict) else None
    if not isinstance(edits, list) or not edits:
        raise ValueError("LLM response missing non-empty 'edits' list")
    cleaned: list[dict[str, str]] = []
    for item in edits:
        if not isinstance(item, dict):
            raise ValueError("Each edit must be an object")
        rel = str(item.get("path") or "").strip()
        target = str(item.get("target") or "")
        replacement = str(item.get("replacement") or "")
        if not rel or not target:
            raise ValueError("Edit requires non-empty 'path' and 'target'")
        cleaned.append({"path": rel, "target": target, "replacement": replacement})
    test_file = str(data.get("test_file") or "").strip() or None
    test_content = str(data.get("test_content") or "") or None
    return cleaned, test_file, test_content


def parse_synthesis_edits(raw_text: str) -> list[dict[str, str]]:
    """Extract structured edits list from raw LLM output."""
    edits, _, _ = parse_synthesis_payload(raw_text)
    return edits


def _apply_edits(wt_dir: Path, edits: list[dict[str, str]]) -> list[str]:
    """Apply edits inside wt_dir after checking protected-path guardrails."""
    blocked = [e["path"] for e in edits if is_protected_path(e["path"])]
    if blocked:
        return blocked
    root = wt_dir.resolve()
    for e in edits:
        fp = (root / e["path"]).resolve()
        if not str(fp).startswith(str(root)):
            return [e["path"]]
        if not fp.is_file():
            raise FileNotFoundError(f"Target file not found in worktree: {e['path']}")
        content = fp.read_text(encoding="utf-8")
        if e["target"] not in content:
            raise ValueError(f"Target snippet not found in {e['path']}")
        fp.write_text(content.replace(e["target"], e["replacement"], 1), encoding="utf-8")
    return []


def synthesize_rsi_proposal(
    *,
    benchmark: dict[str, Any],
    target_files: list[str],
    repo_root: Path | str = REPO_ROOT,
    strategy_id: str = "minimal_fix",
    strategy_instruction: str = "",
    models: tuple[str, ...] = (PRIMARY_RSI_MODEL, ESCALATION_RSI_MODEL),
    max_repair_rounds: int = DEFAULT_MAX_REPAIR_ROUNDS,
    max_llm_calls: int = DEFAULT_MAX_LLM_CALLS,
    negative_memory_path: Path | str = DEFAULT_NEGATIVE_MEMORY_PATH,
    baseline_scorecard: dict[str, Any] | None = None,
    suites: tuple[str, ...] | list[str] = DEFAULT_SUITES,
    skip_tests: bool = False,
    replay_benchmarks: bool = True,
    llm_fn: LLMCallable | None = None,
    out_dir: Path | str = DEFAULT_PROPOSALS_DIR,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Autonomously synthesize and verify a candidate patch in an isolated worktree."""
    validated_models = [validate_rsi_model(m) for m in models]
    root = Path(repo_root).resolve()
    bench_id = str(benchmark.get("id") or "rsi_benchmark")
    neg_notes = _load_negative_notes(bench_id, negative_memory_path)
    caller = llm_fn or _default_llm_call

    base_sc = baseline_scorecard or compute_scorecard(
        repo_root=root,
        benchmarks=[benchmark],
        suites=suites,
        skip_tests=skip_tests,
        replay_benchmarks=replay_benchmarks,
    )

    llm_calls = 0
    repair_rounds = 0
    models_used: list[str] = []
    previous_error = ""
    max_attempts = min(max_llm_calls, max_repair_rounds + 1)

    for attempt in range(max_attempts):
        model = validated_models[min(attempt, len(validated_models) - 1)]
        prompt = build_synthesis_prompt(
            benchmark=benchmark,
            repo_root=root,
            target_files=target_files,
            strategy_id=strategy_id,
            strategy_instruction=strategy_instruction,
            negative_notes=neg_notes,
            previous_error=previous_error,
        )
        try:
            used_model, raw_reply = caller(prompt, model)
        except Exception as exc:
            llm_calls += 1
            models_used.append(model)
            if attempt > 0:
                repair_rounds += 1
            previous_error = f"llm_error: {type(exc).__name__}: {exc}"
            continue
        llm_calls += 1
        models_used.append(used_model)
        if attempt > 0:
            repair_rounds += 1

        try:
            edits, test_file, test_content = parse_synthesis_payload(raw_reply)
        except Exception as exc:
            previous_error = f"parse_error: {exc}"
            continue

        blocked_pre = [e["path"] for e in edits if is_protected_path(e["path"])]
        if test_file and is_protected_path(test_file):
            blocked_pre.append(test_file)
        if blocked_pre:
            return {
                "schema": "decisionsai-rsi-proposal-v1",
                "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "benchmark_id": bench_id,
                "strategy_id": strategy_id,
                "status": "rejected_protected_path",
                "blocked_paths": blocked_pre,
                "changed_files": [],
                "diff": "",
                "llm_calls": llm_calls,
                "repair_rounds": repair_rounds,
                "models_used": models_used,
                "baseline_scorecard": base_sc,
                "candidate_scorecard": None,
                "comparison": None,
            }

        red_green_proof: dict[str, Any] | None = None
        with isolated_experiment_worktree(root) as wt:
            try:
                if test_file and test_content:
                    from distr.core.rsi.red_green import verify_red_green_in_worktree

                    apply_blocked: list[str] = []

                    def _apply_for_rg(w: Path) -> None:
                        b = _apply_edits(w, edits)
                        if b:
                            apply_blocked.extend(b)

                    red_green_proof = verify_red_green_in_worktree(
                        wt,
                        test_rel_path=test_file,
                        test_content=test_content,
                        apply_fix_fn=_apply_for_rg,
                    )
                    if apply_blocked:
                        return {
                            "schema": "decisionsai-rsi-proposal-v1",
                            "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                            "benchmark_id": bench_id,
                            "strategy_id": strategy_id,
                            "status": "rejected_protected_path",
                            "blocked_paths": apply_blocked,
                            "changed_files": [],
                            "diff": "",
                            "llm_calls": llm_calls,
                            "repair_rounds": repair_rounds,
                            "models_used": models_used,
                            "baseline_scorecard": base_sc,
                            "candidate_scorecard": None,
                            "comparison": None,
                        }
                    if not red_green_proof.get("verified"):
                        previous_error = f"red_green_failed: {red_green_proof.get('reason')}"
                        continue
                else:
                    blocked = _apply_edits(wt, edits)
                    if blocked:
                        return {
                            "schema": "decisionsai-rsi-proposal-v1",
                            "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                            "benchmark_id": bench_id,
                            "strategy_id": strategy_id,
                            "status": "rejected_protected_path",
                            "blocked_paths": blocked,
                            "changed_files": [],
                            "diff": "",
                            "llm_calls": llm_calls,
                            "repair_rounds": repair_rounds,
                            "models_used": models_used,
                            "baseline_scorecard": base_sc,
                            "candidate_scorecard": None,
                            "comparison": None,
                        }
            except Exception as exc:
                previous_error = f"apply_error: {exc}"
                continue

            changed_files, diff_text = _collect_worktree_changes(wt)
            cand_sc = compute_scorecard(
                repo_root=wt,
                benchmarks=[benchmark],
                suites=suites,
                skip_tests=skip_tests,
                replay_benchmarks=replay_benchmarks,
            )

        comparison = compare_scorecards(base_sc, cand_sc)
        if cand_sc["fitness_ok"] and not comparison["regressions"]:
            packet: dict[str, Any] = {
                "schema": "decisionsai-rsi-proposal-v1",
                "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                "benchmark_id": bench_id,
                "strategy_id": strategy_id,
                "status": "evaluated",
                "blocked_paths": [],
                "changed_files": changed_files,
                "diff": redact(diff_text),
                "llm_calls": llm_calls,
                "repair_rounds": repair_rounds,
                "models_used": models_used,
                "baseline_scorecard": base_sc,
                "candidate_scorecard": cand_sc,
                "comparison": comparison,
                "red_green_proof": red_green_proof,
            }
            if red_green_proof and red_green_proof.get("verified"):
                packet["eliminated_failure_class"] = str(benchmark.get("failure_class") or "verified_red_green")
            if not dry_run:
                target = Path(out_dir)
                target.mkdir(parents=True, exist_ok=True)
                try:
                    os.chmod(target, 0o700)
                except OSError:
                    pass
                slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", f"{bench_id}_{strategy_id}").strip("_")
                out_path = target / f"proposal_{slug}.json"
                out_path.write_text(json.dumps(packet, indent=2, sort_keys=True) + "\n", encoding="utf-8")
                packet["proposal_file"] = str(out_path)
            return packet

        previous_error = f"fitness_failed: regressions={comparison['regressions']} ratchet_ok={cand_sc['ratchet_ok']}"

    return {
        "schema": "decisionsai-rsi-proposal-v1",
        "timestamp_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "benchmark_id": bench_id,
        "strategy_id": strategy_id,
        "status": "exhausted_budget",
        "blocked_paths": [],
        "changed_files": [],
        "diff": "",
        "llm_calls": llm_calls,
        "repair_rounds": repair_rounds,
        "models_used": models_used,
        "last_error": redact(previous_error),
        "baseline_scorecard": base_sc,
        "candidate_scorecard": None,
        "comparison": None,
    }
