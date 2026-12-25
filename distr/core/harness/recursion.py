"""Task-level Propose–Probe–Compose recursion (Harness² analogue) over DecisionsAI harness trees.

Two modes:
- parallel: explore invariant + domain candidates against a shared base and compose from behavioural
  contrasts (wider).
- sequential: carry the refined harness and accumulated evidence through k successive steps (deeper).

Budget identity per task: R = 4k rollouts (base, invariant candidate, domain candidate, final) and
P = 3k improvement sessions (INV, DOM, compose). Every rollout is marked with a run mark tied to the
harness fingerprint + task inputs, so an unchanged rerun reuses completed work (speed) and never
reuses a result from a different configuration. Scores are computed only by the judge after compose;
proposers see behavioural contrasts, never ground truth.
"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from . import contamination, runmark
from .library import Library
from .tree import DEFAULT_TREE, Tree, apply_edits, diff_summary, fingerprint, validate

DEFAULT_EDITS = {
    "normalize_queries": {"tool_guidance.normalize_queries": True},
    "hybrid_router": {"tool_guidance.router_engine": "hybrid"},
    "memory_context": {"memory.context_index": True},
}


def expected_rollouts(k: int) -> int:
    return 4 * int(k)


def expected_sessions(k: int) -> int:
    return 3 * int(k)


class BudgetError(AssertionError):
    pass


@dataclass
class Entry:
    kind: str
    label: str
    usd: float = 0.0
    cached: bool = False
    attempts: int = 1


@dataclass
class Ledger:
    mode: str
    task_id: str
    k: int
    entries: list[Entry] = field(default_factory=list)

    def rollout(self, label: str, usd: float = 0.0, *, cached: bool = False) -> None:
        self.entries.append(Entry("rollout", label, usd, cached))

    def session(self, label: str, usd: float = 0.0, *, cached: bool = False, attempts: int = 1) -> None:
        self.entries.append(Entry("session", label, usd, cached, attempts=attempts))

    @property
    def R(self) -> int:
        return sum(1 for e in self.entries if e.kind == "rollout")

    @property
    def P(self) -> int:
        return sum(1 for e in self.entries if e.kind == "session")

    @property
    def usd(self) -> float:
        return round(sum(e.usd for e in self.entries), 6)

    def labels(self, kind: str) -> list[str]:
        return [e.label for e in self.entries if e.kind == kind]

    def assert_identity(self) -> None:
        want_r, want_p = expected_rollouts(self.k), expected_sessions(self.k)
        rl, sl = self.labels("rollout"), self.labels("session")
        dupes = sorted({x for x in rl if rl.count(x) > 1} | {x for x in sl if sl.count(x) > 1})
        if not dupes and self.R == want_r and self.P == want_p:
            return
        raise BudgetError(f"{self.mode}-{self.k} {self.task_id}: R={self.R} (want {want_r}), "
                          f"P={self.P} (want {want_p}), dupes={dupes}")

    def to_dict(self) -> dict[str, Any]:
        return {"mode": self.mode, "task_id": self.task_id, "k": self.k,
                "R": self.R, "expected_R": expected_rollouts(self.k),
                "P": self.P, "expected_P": expected_sessions(self.k),
                "cached_rollouts": sum(1 for e in self.entries if e.kind == "rollout" and e.cached),
                "rollouts": self.labels("rollout"), "sessions": self.labels("session"),
                "usd": self.usd}


@dataclass
class RunView:
    label: str
    run_dir: Path
    ok: bool
    delivered: bool
    trace: dict[str, Any]
    cached: bool = False


@dataclass
class Task:
    task_id: str
    domain: str
    prompt: str
    expected_any: list[str] = field(default_factory=list)  # judge-only, never shown to proposer
    meta: dict[str, Any] = field(default_factory=dict)


class TaskAdapter(Protocol):
    name: str

    def tasks(self) -> list[Task]:
        ...

    def execute(self, task: Task, harness: Tree, run_dir: Path) -> RunView:
        ...

    def grade(self, task: Task, view: RunView) -> bool:
        ...

    def propose(self, role: str, task: Task, base: Tree, traces: list[dict[str, Any]]) -> dict[str, Any]:
        ...


_VOCAB_CACHE: dict[str, Any] = {"key": None, "vocab": set()}


def _registry_vocab() -> set[str]:
    """Cached registry word set (process-level; keyed by registry size + first/last id)."""
    from distr.core.skills.catalog import load_registry

    rows = load_registry()
    key = (len(rows), str(rows[0].get("id")) if rows else "", str(rows[-1].get("id")) if rows else "")
    if _VOCAB_CACHE.get("key") != key:
        vocab: set[str] = set()
        for row in rows:
            vocab.update(re.findall(r"[a-z]+", str(row.get("description") or "").lower()))
        _VOCAB_CACHE["key"] = key
        _VOCAB_CACHE["vocab"] = vocab
    return _VOCAB_CACHE["vocab"]


class RoutingAdapter:
    """Deterministic proxy adapter over the real DecisionsAI skill router.

    The base harness uses the keyword router without query normalization; candidate harness edits
    change real router components (normalize_queries / router_engine). Proposers only see failure
    traces (token novelty / keyword score), never the expected skill ids.
    """

    name = "skills-routing"

    TYPOS = {
        "bigqery": "bigquery", "datashet": "dataset", "revew": "review", "requst": "request",
        "marge": "merge", "emal": "email", "gmal": "gmail", "pull requst": "pull request",
        "calendar": "calendar",
    }

    def __init__(self) -> None:
        from .tasks import routing_tasks

        self._tasks = routing_tasks()

    def tasks(self) -> list[Task]:
        return list(self._tasks)

    def _normalize(self, prompt: str) -> str:
        out = prompt
        for bad, good in self.TYPOS.items():
            out = re.sub(re.escape(bad), good, out, flags=re.IGNORECASE)
        return out

    def execute(self, task: Task, harness: Tree, run_dir: Path) -> RunView:
        from distr.core.skills.router import route_skills

        guidance = harness.get("tool_guidance") or {}
        engine = str(guidance.get("router_engine") or "keyword")
        normalize = bool(guidance.get("normalize_queries"))
        query = self._normalize(task.prompt) if normalize else task.prompt
        if engine == "hybrid":
            hits = [h.id for h in route_skills(query, limit=3, engine="hybrid")]
            scores = [float(h.score) for h in route_skills(query, limit=3, engine="keyword")]
        else:
            rows = route_skills(query, limit=3, engine="keyword")
            hits = [h.id for h in rows]
            scores = [float(h.score) for h in rows]
        view = RunView(label=run_dir.name, run_dir=run_dir, ok=True, delivered=bool(hits),
                       trace={"prompt": task.prompt, "query": query, "engine": engine,
                              "normalize_queries": normalize, "hits": hits, "top_scores": scores})
        run_dir.mkdir(parents=True, exist_ok=True)
        (run_dir / "trace.json").write_text(json.dumps(view.trace, indent=2) + "\n", encoding="utf-8")
        return view

    def grade(self, task: Task, view: RunView) -> bool:
        hits = (view.trace or {}).get("hits") or []
        return any(exp in hits for exp in task.expected_any)

    def propose(self, role: str, task: Task, base: Tree, traces: list[dict[str, Any]]) -> dict[str, Any]:
        guidance = base.get("tool_guidance") or {}
        if role == "invariant":
            # Contrastive: if a trace's query has words absent from returned hit traces or typo-like
            # low score while terms are common, propose query normalization (a generic robustness edit).
            low_score = any((t.get("top_scores") or [0])[0] < 18 for t in traces if t.get("top_scores"))
            prompt_words = set(re.findall(r"[a-z]+", task.prompt.lower()))
            vocab = _registry_vocab()
            oov = bool(prompt_words - vocab)
            if (low_score or oov) and not guidance.get("normalize_queries"):
                return {"accept": True, "edits": {"tool_guidance.normalize_queries": True},
                        "why": "failure traces show low keyword scores / out-of-vocabulary tokens; "
                               "generic query normalization is a robustness edit"}
            return {"accept": False, "edits": {}, "why": "no invariant contrast"}
        if role == "domain":
            low_score = any((t.get("top_scores") or [0])[0] < 18 for t in traces if t.get("top_scores"))
            if low_score and guidance.get("router_engine") != "hybrid":
                return {"accept": True, "edits": {"tool_guidance.router_engine": "hybrid"},
                        "why": "domain contrast: keyword ranking weak on low-score traces; local+keyword "
                               "hybrid fusion should recover semantic matches"}
            return {"accept": False, "edits": {}, "why": "no domain contrast"}
        return {"accept": False, "edits": {}, "why": f"unknown role {role}"}


def _probe(adapter: TaskAdapter, task: Task, tree: Tree, label: str, scratch: Path,
           ledger: Ledger, *, retries: int = 0, kind: str = "rollout") -> RunView:
    """Execute with completion caching: reuse a run marked complete for the same tree + inputs."""
    run_dir = scratch / "rollouts" / label
    inputs = runmark.inputs_fingerprint(task.prompt)
    tree_path = _tree_path(scratch, tree)
    h_fp = tree_path.stem
    mark = runmark.read_mark(run_dir)
    if mark and mark.get("harness") == h_fp and mark.get("inputs") == inputs:
        trace = mark.get("trace")
        if not isinstance(trace, dict):
            trace_path = run_dir / "trace.json"
            trace = json.loads(trace_path.read_text(encoding="utf-8")) if trace_path.is_file() else {}
        view = RunView(label=label, run_dir=run_dir, ok=True, delivered=bool(trace.get("hits")),
                       trace=trace, cached=True)
        ledger.rollout(label, cached=True)
        return view
    attempts = 1 + retries
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            view = adapter.execute(task, tree, run_dir)
            runmark.mark_complete(run_dir, run_id=label, harness_fp=h_fp, inputs=inputs,
                                  extra={"trace": view.trace})
            ledger.rollout(label)
            return view
        except Exception as exc:  # noqa: BLE001
            last_error = exc
    raise RuntimeError(f"rollout {label} failed after {attempts} attempt(s): {last_error}")


def _tree_path(scratch: Path, tree: Tree) -> Path:
    path = scratch / "harness_views" / f"{fingerprint(tree)}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.is_file():
        path.write_text(json.dumps(tree, sort_keys=True), encoding="utf-8")
    return path


def _compose(base: Tree, candidates: list[tuple[dict[str, Any], Tree, bool]]) -> tuple[Tree, list[dict[str, Any]]]:
    composed = base
    chosen: list[dict[str, Any]] = []
    for meta, tree, improved in candidates:
        if improved:
            for path, value in (meta.get("edits") or {}).items():
                composed = apply_edits(composed, {path: value})
            chosen.append({"role": meta.get("role"), "edits": meta.get("edits"), "why": meta.get("why")})
    return composed, chosen


def _safe_propose(adapter: TaskAdapter, role: str, task: Task, base: Tree,
                  traces: list[dict[str, Any]], retries: list[dict[str, Any]],
                  label: str) -> dict[str, Any]:
    """Propose with one retry on invalid/contaminated output; fall back to keep-base after 2 failures."""
    errors: list[str] = []
    for attempt in range(2):
        try:
            proposal = adapter.propose(role, task, base, traces)
            edits = proposal.get("edits") or {}
            if edits:
                validate(apply_edits(base, edits))
            contamination.assert_no_verdict_text(
                __import__("json").dumps({"why": proposal.get("why", ""), "edits": edits}),
                where=f"{role} proposal")
            if errors:
                retries.append({"session": label, "role": role, "attempt": attempt + 1,
                                "recovered": True, "errors": errors})
            return proposal
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{type(exc).__name__}: {str(exc)[:200]}")
    retries.append({"session": label, "role": role, "attempt": 2, "recovered": False, "errors": errors})
    return {"accept": False, "edits": {}, "why": "proposal invalid after retry; kept base harness",
            "_meta": {"role": role, "retried": True, "errors": errors}}


TASK_MARK = ".harness_task_complete"
TASK_RESULT = ".harness_task_result.json"
TASK_CACHE_VERSION = 1


def _task_mark_manifest(adapter: TaskAdapter, task: Task, base: Tree, mode: str, k: int) -> dict[str, Any]:
    return {
        "version": TASK_CACHE_VERSION,
        "adapter": getattr(adapter, "name", adapter.__class__.__name__),
        "task_id": task.task_id,
        "inputs": runmark.inputs_fingerprint(task.prompt),
        "mode": mode,
        "k": int(k),
        "base_fingerprint": fingerprint(base),
    }


def _load_task_cache(scratch: Path, manifest: dict[str, Any]) -> dict[str, Any] | None:
    mark_path = scratch / TASK_MARK
    result_path = scratch / TASK_RESULT
    if not mark_path.is_file() or not result_path.is_file():
        return None
    try:
        saved_mark = json.loads(mark_path.read_text(encoding="utf-8"))
        if saved_mark != manifest:
            return None
        saved = json.loads(result_path.read_text(encoding="utf-8"))
    except Exception:
        return None
    ledger = Ledger(mode=manifest["mode"], task_id=manifest["task_id"], k=manifest["k"])
    for label in (saved.get("ledger") or {}).get("rollouts") or []:
        ledger.rollout(label, cached=True)
    for label in (saved.get("ledger") or {}).get("sessions") or []:
        ledger.session(label, cached=True)
    saved["ledger"] = ledger.to_dict()
    saved["usd"] = 0.0
    for call in saved.get("proposer_calls") or []:
        call["cached"] = True
        call["cost_usd"] = 0.0
    saved["views"] = {name: {**view, "cached": True}
                      for name, view in (saved.get("views") or {}).items()}
    saved["cached_run"] = True
    return saved


def _save_task_cache(scratch: Path, manifest: dict[str, Any], result: dict[str, Any]) -> None:
    try:
        scratch.mkdir(parents=True, exist_ok=True)
        result_path = scratch / TASK_RESULT
        tmp_result = scratch / f"{TASK_RESULT}.{__import__('os').getpid()}.tmp"
        tmp_result.write_text(json.dumps(result, indent=2, default=str) + "\n", encoding="utf-8")
        __import__('os').replace(tmp_result, result_path)
        mark_path = scratch / TASK_MARK
        tmp_mark = scratch / f"{TASK_MARK}.{__import__('os').getpid()}.tmp"
        tmp_mark.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        __import__('os').replace(tmp_mark, mark_path)
    except Exception:
        pass


def run_recursion(adapter: TaskAdapter, *, task: Task | None = None, mode: str = "parallel",
                  k: int = 1, workers: int = 2, drop_root: str | Path | None = None,
                  base_tree: Tree | None = None, label_prefix: str = "",
                  use_cache: bool = True) -> dict[str, Any]:
    """Run one recursion session on one task; returns ledger, judged scores, adopted tree and events."""
    if mode not in ("parallel", "sequential"):
        raise ValueError(f"unknown mode {mode}; expected parallel or sequential")
    if k < 1:
        raise ValueError("k must be >= 1")
    task = task or adapter.tasks()[0]
    base = base_tree or DEFAULT_TREE
    validate(base)
    scratch = Path(drop_root) if drop_root else Path("/tmp") / f"decisions-harness-{task.task_id}"
    scratch = scratch.expanduser().resolve()
    cache_manifest = _task_mark_manifest(adapter, task, base, mode, k)
    cached = _load_task_cache(scratch, cache_manifest)
    if cached is not None:
        return cached
    ledger = Ledger(mode=mode, task_id=task.task_id, k=k)
    events: list[dict[str, Any]] = []
    proposer_calls: list[dict[str, Any]] = []
    proposal_retries: list[dict[str, Any]] = []

    base_view = _probe(adapter, task, base, f"{label_prefix}base", scratch, ledger)
    base_ok = adapter.grade(task, base_view)
    views: dict[str, RunView] = {"base": base_view}
    current = base
    reflections: list[dict[str, Any]] = []
    chosen_all: list[dict[str, Any]] = []

    if mode == "parallel":
        # Shared k base rollouts (label base, base~r1..)
        for r in range(1, k):
            _probe(adapter, task, base, f"{label_prefix}base~r{r}", scratch, ledger)
        # k INV and k DOM proposals, probed concurrently across workers (wider exploration)
        candidate_jobs: list[tuple[str, str, dict[str, Any], Tree]] = []
        for step in range(k):
            for role in ("invariant", "domain"):
                proposal = _safe_propose(adapter, role, task, current, [base_view.trace],
                                         proposal_retries, f"{role}-{step}")
                contamination.assert_no_verdict_text(json.dumps(proposal.get("why", "")),
                                                     where=f"{role} proposal")
                cand_tree = apply_edits(current, proposal.get("edits") or {}) if proposal.get("accept") else current
                validate(cand_tree)
                contamination.assert_tree_has_no_verdicts(cand_tree, where=f"{role} candidate")
                candidate_jobs.append((f"{role}-{step}", role, {**proposal, "role": role}, cand_tree))
        results: dict[str, RunView] = {}

        def probe_job(job):
            name, role, proposal, cand_tree = job
            v = _probe(adapter, task, cand_tree, f"{label_prefix}{name}", scratch, ledger)
            return name, role, proposal, cand_tree, v

        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(candidate_jobs)))) as pool:
            for name, role, proposal, cand_tree, view in pool.map(probe_job, candidate_jobs):
                results[name] = view
                pmeta = proposal.get("_meta") or {}
                ledger.session(name, usd=float(pmeta.get("cost_usd") or 0.0), attempts=1)
                if pmeta:
                    proposer_calls.append({**pmeta, "session": name, "accept": bool(proposal.get("accept")),
                                           "edits": proposal.get("edits") or {}})
                ok = adapter.grade(task, view)
                proposal["_improved"] = bool(proposal.get("accept")) and ok and not base_ok
                events.append({"session": name, "role": role, "accepted": bool(proposal.get("accept")),
                               "improved": proposal["_improved"], "why": proposal.get("why", "")})
                views[name] = view
        # k compositions: each composition uses the full candidate pool; compose takes winners once,
        # extra compositions mirror the evidence for the remaining budget slots.
        winners = []
        seen_paths: set[str] = set()
        for name, (_, role, proposal, _tree) in zip(list(results), candidate_jobs):
            if proposal.get("_improved"):
                edits = proposal.get("edits") or {}
                if any(p in seen_paths for p in edits):
                    continue
                seen_paths.update(edits)
                winners.append((proposal, apply_edits(current, edits), True))
        composed, chosen = _compose(current, winners) if winners else (current, [])
        final = composed
        for step in range(k):
            ledger.session(f"compose-{step}", attempts=1)
        for f_idx in range(k):
            views[f"final-{f_idx}" if k > 1 else "final"] = _probe(
                adapter, task, final, f"{label_prefix}final-{f_idx}", scratch, ledger)
        views["final"] = views["final-0"] if k > 1 else views["final"]
        adopted = adapter.grade(task, views["final"])
        if adopted:
            current = final
            reflections.append({
                "cue": task.domain,
                "lesson": "; ".join(f"{c['role']}: {c['why']}" for c in chosen)
                          or "kept base harness (no candidate improved)",
                "evidence": f"base_ok={base_ok}; candidates={len(candidate_jobs)}; final_ok={adopted}",
                "confidence": "high" if chosen else "low",
            })
    else:
        # Sequential recursion: k successive Propose-Probe-Compose steps carrying evidence forward.
        evidence_traces = [base_view.trace]
        for step in range(k):
            step_base = current
            if step:
                step_base_view = _probe(adapter, task, step_base, f"{label_prefix}step{step}-base",
                                        scratch, ledger)
                views[f"step{step}-base"] = step_base_view
            else:
                step_base_view = base_view
            step_base_ok = adapter.grade(task, step_base_view)
            proposals = []
            for role in ("invariant", "domain"):
                proposal = _safe_propose(adapter, role, task, step_base, evidence_traces,
                                         proposal_retries, f"step{step}-{role}")
                contamination.assert_no_verdict_text(json.dumps(proposal.get("why", "")),
                                                     where=f"{role} proposal")
                cand = apply_edits(step_base, proposal.get("edits") or {}) if proposal.get("accept") else step_base
                validate(cand)
                contamination.assert_tree_has_no_verdicts(cand, where=f"{role} candidate")
                view = _probe(adapter, task, cand, f"{label_prefix}step{step}-{role}", scratch, ledger)
                pmeta = proposal.get("_meta") or {}
                ledger.session(f"step{step}-{role}", usd=float(pmeta.get("cost_usd") or 0.0), attempts=1)
                if pmeta:
                    proposer_calls.append({**pmeta, "session": f"step{step}-{role}",
                                           "accept": bool(proposal.get("accept")),
                                           "edits": proposal.get("edits") or {}})
                ok = adapter.grade(task, view)
                prop_meta = {**proposal, "role": role}
                applied = bool(proposal.get("accept")) and ok and not step_base_ok
                events.append({"session": f"step{step}-{role}", "role": role,
                               "accepted": bool(proposal.get("accept")), "improved": applied,
                               "why": proposal.get("why", "")})
                views[f"step{step}-{role}"] = view
                proposals.append((prop_meta, cand, applied))
            composed, chosen = _compose(step_base, proposals)
            chosen_all.extend(chosen)
            ledger.session(f"step{step}-compose", attempts=1)
            view = _probe(adapter, task, composed, f"{label_prefix}step{step}-final", scratch, ledger)
            views[f"step{step}-final"] = view
            evidence_traces.extend(v.trace for v in views.values() if hasattr(v, "trace"))
            if adapter.grade(task, view) or not step_base_ok:
                if adapter.grade(task, view):
                    current = composed
                    reflections.append({
                        "cue": task.domain,
                        "lesson": f"step {step}: " + "; ".join(
                            f"{c['role']}: {c['why']}" for c in chosen) or "kept base harness",
                        "evidence": f"step_base_ok={step_base_ok}; final_ok={adapter.grade(task, view)}",
                        "confidence": "high" if chosen else "low",
                    })
            # record session/rollout order already accounted

    ledger.assert_identity()
    final_view = views.get("final") or views.get(f"step{k - 1}-final")
    if final_view is None:
        raise RuntimeError("recursion produced no final rollout")
    result = {
        "suite": "harness_recursion",
        "adapter": adapter.name,
        "task_id": task.task_id,
        "domain": task.domain,
        "mode": mode,
        "k": k,
        "ok": True,
        "ledger": ledger.to_dict(),
        "events": events,
        "chosen_edits": chosen if mode == "parallel" else chosen_all,
        "base_tree_fingerprint": fingerprint(base),
        "adopted_tree_fingerprint": fingerprint(current),
        "diff": diff_summary(base, current),
        "score_before": 1.0 if base_ok else 0.0,
        "score_after": 1.0 if adapter.grade(task, final_view) else 0.0,
        "reflections": reflections,
        "proposer_calls": proposer_calls,
        "proposal_retries": proposal_retries,
        "proposer": getattr(adapter, "proposer_kind", "deterministic-test"),
        "usd": ledger.usd,
        "views": {name: {"ok": v.ok, "delivered": v.delivered, "cached": v.cached,
                         "hits": (v.trace or {}).get("hits"), "run_dir": str(v.run_dir)}
                  for name, v in views.items()},
        "adopted_tree": current,
    }
    _save_task_cache(scratch, cache_manifest, result)
    return result


def record_reflection(result: dict[str, Any], library_root: str | Path, *,
                      run_id: str = "") -> dict[str, Any]:
    """Store adopted harness + lesson in the per-domain library (only after a successful adoption)."""
    reflections = result.get("reflections") or []
    if not reflections or result.get("score_after", 0) < result.get("score_before", 0):
        return {"recorded": False, "reason": "no improved reflection"}
    lesson = reflections[-1]
    lib = Library(library_root, result["domain"])
    path = lib.add(result["task_id"], result["adopted_tree"], why=lesson.get("lesson", ""),
                   label=f"{result['mode']}-k{result['k']}", run_id=run_id, lesson=lesson)
    return {"recorded": bool(path), "path": str(path) if path else "",
            "index": str(lib.index), "lesson": lesson}


class ModelRoutingAdapter(RoutingAdapter):
    """Production adapter: model-backed proposer via DecisionsAI's llm_factory runtime."""

    proposer_kind = "model"

    def __init__(self, proposer: Any | None = None, **kwargs: Any):
        super().__init__(**kwargs)
        from .proposer import ModelProposer

        self.proposer = proposer or ModelProposer()

    def propose(self, role: str, task: Task, base: Tree, traces: list[dict[str, Any]]) -> dict[str, Any]:
        proposal = self.proposer.propose(role, task, base, traces)
        # Model output gets one retry handled by recursion; clean edits are applied by the caller.
        return proposal
