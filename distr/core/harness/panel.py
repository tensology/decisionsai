"""Harness panel view-model API + confirmation-gated actions (backed by real evidence/state).

Reads live product state and dated evidence under `<root>/docs/release-evidence/`; every section
returns `available` + `empty_state` when evidence is missing. Actions require a checksum-bound
propose/confirm token and append a receipt; dry-run only returns a plan.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from distr.core.harness.library import Library, library_root_for
from distr.core.harness.profile import profile_settings

PROJECT_ROOT = Path(__file__).resolve().parents[3]
ALLOWED_ACTIONS = ("run_recursion", "run_flywheel", "run_cycle")


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _root(root: str | Path | None) -> Path:
    return Path(root or PROJECT_ROOT).expanduser().resolve()


def _evidence_dir(root: Path) -> Path:
    return root / "docs" / "release-evidence"


def _latest_json(root: Path, pattern: str) -> dict[str, Any] | None:
    base = _evidence_dir(root)
    files = sorted(base.glob(pattern)) if base.is_dir() else []
    for path in reversed(files):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("_path", str(path))
                return data
        except Exception:
            continue
    return None


def _empty(message: str) -> dict[str, Any]:
    return {"available": False, "empty_state": message}


def panel_profile(root: Path) -> dict[str, Any]:
    try:
        settings = profile_settings()
        return {"available": True, **settings}
    except Exception as exc:  # noqa: BLE001
        return _empty(f"profile unavailable: {exc}")


def panel_scorecard(root: Path) -> dict[str, Any]:
    data = _latest_json(root, "*-baseline-scorecard.json")
    if not data:
        return _empty("no scorecard evidence yet — run scripts/baseline_scorecard.py")
    return {"available": True, "generated_at": data.get("generated_at"),
            "path": data.pop("_path", ""), "scorecard": data}


def panel_dhb(root: Path) -> dict[str, Any]:
    latest = None
    dhb_dir = _evidence_dir(root) / "dhb"
    dhb_latest = dhb_dir / "latest.json"
    if dhb_latest.is_file():
        try:
            latest = json.loads(dhb_latest.read_text(encoding="utf-8"))
        except Exception:
            latest = None
    if not latest:
        data = _latest_json(root, "*-p13-dhb-recursive.json")
        if data:
            return {"available": True, "source": "p13_recursive_evidence",
                    "path": data.pop("_path", ""),
                    "leaderboard": [{**{k: (data.get("recursive_row") or {}).get(k) for k in (
                        "harness", "model", "overall", "correctness", "routing_correctness",
                        "safety", "frugality", "review_yield", "proof_quality")},
                        "recursion_mode": (data.get("recursive_row") or {}).get("recursion_mode", ""),
                        "recursion_k": (data.get("recursive_row") or {}).get("recursion_k", 0),
                        "recursion_verified": (data.get("recursive_row") or {}).get("recursion_verified", False)}]
                    if data.get("recursive_row") else [],
                    "recursive_evidence": data}
        return _empty("no DHB benchmark evidence yet — run scripts/dhb.py run --ci")
    # merge external submission rows from this root's external index (latest per harness/model)
    ext_rows: list[dict[str, Any]] = []
    ext_index = dhb_dir / "external" / "index.jsonl"
    if ext_index.is_file():
        latest_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for line in ext_index.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                entry = json.loads(line)
            except ValueError:
                continue
            row = entry.get("row") if isinstance(entry, dict) else None
            if isinstance(row, dict) and row.get("harness"):
                latest_by_key[(str(row.get("harness")), str(row.get("model")))] = row
        ext_rows = [latest_by_key[k] for k in sorted(latest_by_key)]
    rows = list(latest.get("rows") or [])
    if ext_rows:
        builtin = [r for r in rows if not any(r.get("harness") == e["harness"] and r.get("model") == e["model"]
                                              for e in ext_rows)]
        rows = builtin + ext_rows
    base_rows = latest.get("leaderboard") or (rows and [
        {k: r.get(k) for k in ("harness", "model", "label", "overall", "correctness",
                               "routing_correctness", "safety", "frugality", "review_yield",
                               "proof_quality", "task_pass_rate", "avg_tokens_per_task",
                               "avg_tool_calls_per_task", "source",
                               "recursion_mode", "recursion_k", "recursion_verified",
                               "recursion_tree_fingerprint")}
        for r in sorted(rows, key=lambda r: (-(r.get("overall") or 0), r.get("harness"), r.get("model")))
    ])
    if ext_rows:
        by_key = {(r.get("harness"), r.get("model")): r for r in ext_rows}
        merged = []
        for r in base_rows:
            key = (r.get("harness"), r.get("model"))
            merged.append(by_key.pop(key, r))
        merged.extend(sorted(by_key.values(), key=lambda r: (-(r.get("overall") or 0), r.get("harness"), r.get("model"))))
        base_rows = merged
    leaderboard = []
    for row in base_rows:
        item = dict(row)
        item.setdefault("recursion_mode", "")
        item.setdefault("recursion_k", 0)
        item.setdefault("recursion_verified", False)
        leaderboard.append(item)
    return {"available": True, "source": "dhb_latest",
            "date": latest.get("date"), "reproducibility": latest.get("reproducibility"),
            "ok": latest.get("ok"), "external_rows": len(ext_rows) or latest.get("external_rows", 0),
            "leaderboard": leaderboard,
            "columns": ["harness", "model", "recursion", "overall", "correctness",
                        "routing_correctness", "safety", "frugality", "review_yield",
                        "proof_quality"]}


def panel_ops(root: Path) -> dict[str, Any]:
    try:
        from distr.core.ops.continuous import ops_status

        status = ops_status(root)
        return {"available": True, "status": status}
    except Exception as exc:  # noqa: BLE001
        data = _latest_json(root, "*-ops-nightly.json")
        if data:
            return {"available": True, "source": "ops_evidence", "ops": data}
        return _empty(f"ops status unavailable: {exc}")


def panel_corpus(root: Path) -> dict[str, Any]:
    try:
        from distr.core.judgment.corpus import corpus_stats

        stats = corpus_stats()
        if not stats.get("records"):
            return {"available": False, "empty_state": "judgment corpus is empty — nightlies will fill it",
                    "stats": stats}
        return {"available": True, **stats}
    except Exception as exc:  # noqa: BLE001
        return _empty(f"corpus unavailable: {exc}")


def panel_packs(root: Path) -> dict[str, Any]:
    try:
        from distr.core.packs.pack import list_packs

        packs = list_packs()
        if not packs:
            return {"available": False, "empty_state": "no published packs", "packs": []}
        return {"available": True, "packs": [{k: p.get(k) for k in (
            "id", "name", "version", "publisher", "verified", "issues", "badge")} for p in packs]}
    except Exception as exc:  # noqa: BLE001
        return _empty(f"packs unavailable: {exc}")


def panel_recursion(root: Path) -> dict[str, Any]:
    sections: dict[str, Any] = {}
    for name, pattern in (("proxy", "*-harness2-recursion.json"),
                          ("live", "*-p10-live.json"),
                          ("sweep", "*-p12-sweep.json"),
                          ("fleet", "*-p14-fleet.json"),
                          ("cross_harness", "*-p11-cross-harness.json")):
        data = _latest_json(root, pattern)
        if data:
            data.pop("_path", None)
            sections[name] = data
    if not sections:
        return _empty("no recursion runs recorded yet — run decisions harness run")
    return {"available": True, "sources": sections}


def panel_library(root: Path) -> dict[str, Any]:
    candidates: list[Path] = []
    primary = library_root_for(root)
    if primary is not None and primary.is_dir():
        candidates.append(primary)
    ev = _evidence_dir(root)
    if ev.is_dir():
        for lib_dir in sorted(ev.glob("**/library")):
            if lib_dir.is_dir() and lib_dir not in candidates:
                candidates.append(lib_dir)
    if not candidates:
        return {**_empty("experience library is empty — adopt a recursion lesson first"), "domains": {}}
    lib_root = candidates[-1]
    domains: dict[str, Any] = {}
    for d in sorted(p.name for p in lib_root.iterdir() if p.is_dir()):
        lib = Library(lib_root, d)
        entries = lib.entries()
        if not entries:
            continue
        lessons = {}
        for e in entries:
            exp = lib.entry_dir(e) / "EXPERIENCE.md"
            lessons[e] = exp.read_text(encoding="utf-8") if exp.is_file() else ""
        domains[d] = {"index": str(lib.index) if lib.exists() else "", "entries": entries,
                      "lessons": lessons}
    if not domains:
        return {**_empty("experience library has no entries yet"), "domains": {}}
    return {"available": True, "root": str(lib_root), "domains": domains}


def panel_timeline(root: Path) -> dict[str, Any]:
    entries: list[dict[str, Any]] = []
    cycles_dir = root / ".decisions" / "harness" / "cycles"
    index = cycles_dir / "index.jsonl" if cycles_dir.is_dir() else None
    if index and index.is_file():
        for line in index.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            entries.append({"kind": "cycle", **row})
    # run marks summarised from latest cleanup sweep evidence
    marks = 0
    for pattern in ("*-p12-sweep.json", "*-p14-fleet.json"):
        data = _latest_json(root, pattern)
        if data:
            marks = max(marks, int(data.get("run_marks") or 0))
    p15 = _latest_json(root, "*-p15-cycle.json")
    if p15:
        entries.append({"kind": "cycle_evidence", "created_at": p15.get("generated_at"),
                        "accepted": (p15.get("live_repo_cycle") or {}).get("accepted"),
                        "seeded_fix": (p15.get("seeded_fix") or {}).get("accepted"),
                        "reject_rolled_back": (p15.get("simulated_reject") or {}).get("rolled_back")})
    if not entries and not marks:
        return _empty("no recursion or cycle history yet")
    return {"available": True, "cycles": entries, "run_marks": marks,
            "history_path": str(index) if index and index.is_file() else ""}


def panel_data(root: str | Path | None = None) -> dict[str, Any]:
    base = _root(root)
    sections = {
        "profile": panel_profile(base),
        "scorecard": panel_scorecard(base),
        "dhb": panel_dhb(base),
        "ops": panel_ops(base),
        "corpus": panel_corpus(base),
        "packs": panel_packs(base),
        "recursion": panel_recursion(base),
        "library": panel_library(base),
        "timeline": panel_timeline(base),
    }
    return {
        "suite": "harness_panel",
        "generated_at": _now(),
        "root": str(base),
        "sections": sections,
        "available_sections": sorted(k for k, v in sections.items() if v.get("available")),
        "empty_sections": sorted(k for k, v in sections.items() if not v.get("available")),
    }


def action_plan(action: str, params: dict[str, Any] | None = None,
                root: str | Path | None = None) -> dict[str, Any]:
    if action not in ALLOWED_ACTIONS:
        raise ValueError(f"unknown harness panel action {action!r}; allowed {ALLOWED_ACTIONS}")
    params = dict(params or {})
    plans = {
        "run_recursion": ["propose-probe-compose", "model_proposer", "library", "runmark"],
        "run_flywheel": ["harvest_judgments", "train_local_model", "factory_dry_run",
                         "dhb_summary", "ops_status"],
        "run_cycle": ["collect_failures", "factory_gate", "recursion_sweep", "rejudge",
                      "adoption_gate", "history"],
    }
    return {"action": action, "params": params, "dry_run": True, "root": str(_root(root)),
            "would_run": plans[action]}


def propose_panel_action(action: str, params: dict[str, Any] | None = None,
                         root: str | Path | None = None) -> dict[str, Any]:
    if action not in ALLOWED_ACTIONS:
        raise ValueError(f"unknown harness panel action {action!r}; allowed {ALLOWED_ACTIONS}")
    from distr.core.trust.propose_confirm import ChangeItem, propose

    params = dict(params or {})
    args = {"action": action, "params": params}
    detail = f"{action} " + json.dumps(params, sort_keys=True, default=str)
    item = ChangeItem(target=f"harness:action:{action}", action="execute", detail=detail,
                      before={"executed": False},
                      after={"executed": True, "action": action, "params": params})
    proposal = propose(f"panel.{action}", args, [item], session_id="harness-panel")
    return {"ok": True, "action": action, "params": params,
            "token_id": proposal["token_id"], "checksum": proposal["checksum"],
            "readable": proposal["readable"], "expires_at": proposal["expires_at"],
            "items": proposal["items"]}


def _execute_action(action: str, params: dict[str, Any], root: Path) -> dict[str, Any]:
    if action == "run_flywheel":
        from distr.core.harness.flywheel import run_flywheel

        result = run_flywheel(root=root)
        return {"ok": bool(result.get("ok")), "summary": {
            "corpus_records": ((result.get("steps") or {}).get("corpus") or {}).get("stats", {}).get("records"),
            "dhb": (result.get("steps") or {}).get("dhb")}}
    if action == "run_cycle":
        from distr.core.harness.cycle import run_cycle

        result = run_cycle(root)
        return {"ok": bool(result.get("ok")), "summary": {
            k: result.get(k) for k in ("cycle_id", "accepted", "promoted", "rolled_back",
                                       "rollback_reason", "gates")}}
    if action == "run_recursion":
        from distr.core.harness.action import run_harness_action

        summary = run_harness_action({
            "task_id": params.get("task_id") or "noisy-code-review",
            "mode": params.get("mode") or "parallel",
            "k": int(params.get("k") or 1), "workers": int(params.get("workers") or 2),
            "root": str(root)})
        return {"ok": bool(summary.get("ok")), "summary": {
            k: summary.get(k) for k in ("task_id", "domain", "mode", "k", "score_before",
                                        "score_after", "chosen_edits", "ledger", "usd",
                                        "proposer", "library")}}
    raise ValueError(f"unknown harness panel action {action!r}")


def execute_panel_action(action: str, params: dict[str, Any] | None, token: str,
                         root: str | Path | None = None) -> dict[str, Any]:
    if action not in ALLOWED_ACTIONS:
        raise ValueError(f"unknown harness panel action {action!r}; allowed {ALLOWED_ACTIONS}")
    from distr.core.trust.propose_confirm import confirm

    base = _root(root)
    params = dict(params or {})
    args = {"action": action, "params": params}
    confirmation = confirm(str(token), tool=f"panel.{action}", args=args,
                           session_id="harness-panel")
    result = _execute_action(action, params, base)
    receipt_id = ""
    try:
        from distr.core.trust.receipts import append_receipt

        row = append_receipt("harness_panel_action", {
            "action": action, "params": params, "ok": bool(result.get("ok")),
            "token_id": token, "summary": result.get("summary")})
        receipt_id = str((row or {}).get("receipt_id") or "")
    except Exception:
        receipt_id = ""
    return {"ok": bool(result.get("ok")), "action": action, "params": params,
            "confirmed_at": confirmation.get("used_at"), "receipt_id": receipt_id,
            "result": result.get("summary")}
