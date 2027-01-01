"""Fleet orchestrator: partition → policy/budget inheritance → leases → merge queue → records."""

from __future__ import annotations

import json
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from distr.core.fleet.leases import LeaseStore
from distr.core.fleet.merge_queue import MergeQueue
from distr.core.fleet.partition import partition_cards


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _git(root: Path, *args: str) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                              timeout=90, check=False)
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except Exception as exc:  # noqa: BLE001
        return 1, "", str(exc)


def make_agent_branch(
    root: str | Path,
    agent_id: str,
    card_id: str,
    files: dict[str, str],
    *,
    base: str = "main",
    commit_message: str | None = None,
) -> dict[str, Any]:
    """Simulate an agent's branch: create branch from base, write files, commit, return to base."""
    repo = Path(root).expanduser().resolve()
    branch = f"fleet/{agent_id}/{card_id}"
    _git(repo, "checkout", base)
    rc, _out, err = _git(repo, "checkout", "-B", branch, base)
    if rc != 0:
        raise RuntimeError(f"cannot create branch {branch}: {err}")
    written: list[str] = []
    for rel, content in (files or {}).items():
        target = repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(str(content), encoding="utf-8")
        written.append(rel)
    _git(repo, "add", *written if written else ["."])
    rc, out, err = _git(repo, "commit", "-m", commit_message or f"fleet: {card_id} by {agent_id}")
    if rc != 0 and "nothing to commit" not in (out + err):
        _git(repo, "checkout", base)
        raise RuntimeError(f"agent commit failed: {err[:200]}")
    _rc, sha, _err = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", base)
    return {"branch": branch, "sha": sha, "files": sorted(written), "agent_id": agent_id, "card_id": card_id}


def _fleet_runs_path() -> Path:
    try:
        from distr.core.trust.receipts import trust_root

        return trust_root() / "fleet_runs.jsonl"
    except Exception:
        return Path(__file__).resolve().parents[3] / ".decisions" / "fleet_runs.jsonl"


def fleet_status() -> dict[str, Any]:
    path = _fleet_runs_path()
    if not path.is_file():
        return {"runs": 0, "latest": None}
    rows = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    latest = rows[-1] if rows else None
    return {"runs": len(rows), "latest": {
        k: latest.get(k) for k in ("run_id", "root", "agents", "cards", "waves", "merged",
                                   "auto_reverted", "conflicts", "conflict_rate",
                                   "throughput_factor", "max_concurrent_agents", "created_at")
    } if latest else None}


def run_fleet(
    root: str | Path,
    cards: list[dict[str, Any]],
    *,
    agents: int = 10,
    test_command: Any = None,
    post_merge_test_command: Any = None,
    agent_budgets: dict[str, dict[str, Any]] | None = None,
    lease_ttl: int = 3600,
    dry_run: bool = False,
    main_branch: str = "main",
    lease_store: LeaseStore | None = None,
    record_tracks: bool = True,
) -> dict[str, Any]:
    """Plan and (unless dry_run) execute a fleet run: waves, leases, merge queue, fleet record."""
    started = time.perf_counter()
    base = Path(root).expanduser().resolve()
    plan = partition_cards(base, cards, agents=agents)
    by_id = {str(c.get("card_id") or c.get("id") or ""): c for c in cards if isinstance(c, dict)}
    entries_by_id = {e["card_id"]: e for e in plan["cards"]}

    from distr.core.trust.policy_engine import evaluate, load_engine

    engine = load_engine()
    policy_meta = {"fleet.agent.work": True}
    prepared: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for wave in plan["wave_entries"]:
        for cid in wave:
            entry = entries_by_id[cid]
            card = by_id.get(cid, {})
            agent = entry["agent_id"]
            budget = (agent_budgets or {}).get(agent)
            if budget and budget.get("max_cost_usd") is not None:
                cap = float(budget.get("max_cost_usd") or 0)
                spent = float(budget.get("spent_usd", card.get("spent_usd", 0.0)) or 0.0)
                if cap >= 0 and spent >= cap:
                    skipped.append({"card_id": cid, "agent_id": agent, "reason": "budget_exhausted",
                                    "spent_usd": spent, "max_cost_usd": cap})
                    continue
            policy = evaluate(engine, "fleet.agent.work",
                              {"card": cid, "task": str(card.get("description") or card.get("title") or "")},
                              mode="fleet", interactive=False, tool_meta=policy_meta)
            if policy["decision"] != "allow":
                skipped.append({"card_id": cid, "agent_id": agent, "reason": f"policy_{policy['decision']}",
                                "checker_hits": [h["name"] for h in policy.get("checker_hits") or []],
                                "reasons": policy["reasons"]})
                continue
            card_title = str(card.get("title") or entry["title"] or "")
            card_desc = str(card.get("description") or entry["description"] or "")
            matched_skills: list[str] = []
            try:
                from distr.core.agent.skill_awareness import resolve_skill_ids_for_task

                matched_skills = resolve_skill_ids_for_task(f"{card_title} {card_desc}", limit=3)
            except Exception:
                matched_skills = []
            prepared.append({
                "card_id": cid, "agent_id": agent, "branch": str(card.get("branch") or entry["branch"] or ""),
                "title": card_title,
                "description": card_desc,
                "skills": matched_skills,
                "files": entry["files"], "symbols": entry["symbols"], "lease_keys": entry["lease_keys"],
                "policy_decision": policy["decision"], "policy_digest": policy.get("policy_digest"),
                "cost_usd": float(card.get("cost_usd") or 0.0),
            })
    prepared_ids = {p["card_id"] for p in prepared}
    waves_effective = [w for w in plan["wave_entries"] if any(cid in prepared_ids for cid in w)]
    if dry_run:
        return {
            "dry_run": True,
            "run_id": "",
            "root": str(base),
            "agents": int(agents),
            "cards": len(cards),
            "waves": [{"wave": i + 1, "cards": [cid for cid in w if cid in prepared_ids]}
                      for i, w in enumerate(waves_effective)],
            "prepared": [{"card_id": p["card_id"], "agent_id": p["agent_id"], "branch": p["branch"],
                          "skills": p.get("skills") or [],
                          "lease_keys": p["lease_keys"], "policy_decision": p["policy_decision"]}
                         for p in prepared],
            "skipped": skipped,
            "policy_digest": engine.digest,
            "would_merge": len(prepared),
            "conflicts": plan["conflicts"],
        }

    leases = lease_store or LeaseStore()
    queue = MergeQueue(base, test_command=test_command, post_merge_test_command=post_merge_test_command)
    results: list[dict[str, Any]] = []
    lease_conflicts: list[dict[str, Any]] = []
    tracks: list[dict[str, Any]] = []
    run_id = f"fleet-{uuid.uuid4().hex[:10]}"
    deferred_lease: list[dict[str, Any]] = []

    def process_wave(wave_cards: list[dict[str, Any]]) -> None:
        granted: list[dict[str, Any]] = []
        for entry in wave_cards:
            lease = leases.acquire(entry["agent_id"], entry["lease_keys"], ttl_seconds=lease_ttl,
                                   card_id=entry["card_id"])
            if lease["ok"]:
                granted.append(entry)
            else:
                deferred_lease.append(entry)
                lease_conflicts.append({"card_id": entry["card_id"], "agent_id": entry["agent_id"],
                                        "conflicts": lease["conflicts"]})
        if not granted:
            return
        wave_results = queue.process(granted, main_branch=main_branch)
        for result in wave_results:
            entry = next((g for g in granted if g["card_id"] == result["card_id"]), None)
            if entry is not None:
                result["agent_id"] = entry["agent_id"]
                result["files"] = entry["files"]
                result["policy_decision"] = entry["policy_decision"]
                result["policy_digest"] = entry["policy_digest"]
                leases.release(entry["agent_id"], entry["lease_keys"])
            results.append(result)
            if result.get("merged") and record_tracks:
                try:
                    from distr.core.workflow.revert import record_track

                    track = record_track(
                        base, f"fleet-{result['card_id']}", card_id=result["card_id"], phase="fleet",
                        task=str((entry or {}).get("title") or ""), commits=result.get("commits") or [],
                        files=result.get("files") or [], base_sha=result.get("base_sha") or "",
                    )
                    tracks.append(track)
                    result["track_id"] = track.get("track_id")
                except Exception as exc:  # noqa: BLE001
                    result["track_error"] = str(exc)[:160]

    for wave in waves_effective:
        wave_entries = [p for p in prepared if p["card_id"] in set(wave)]
        process_wave(wave_entries)
    if deferred_lease:
        # retry lease-deferred cards once after the main waves; release any leftover leases
        retry = list(deferred_lease)
        deferred_lease.clear()
        process_wave(retry)
    for p in prepared:
        leases.release(p["agent_id"], p["lease_keys"])

    merged = [r for r in results if r.get("merged")]
    auto_reverted = [r for r in results if r.get("auto_reverted")]
    merge_conflicts = [r for r in results if r.get("status") == "conflict"]
    other_failed = [r for r in results if r.get("status") not in {"merged", "auto_reverted", "conflict"}
                    and (not r.get("merged"))]
    processed = len(results)
    waves_used = max(1, len(waves_effective)) if processed else 0
    conflict_total = len(merge_conflicts) + len(plan["conflicts"]) + len(lease_conflicts)
    record = {
        "run_id": run_id,
        "root": str(base),
        "created_at": _now(),
        "agents": int(agents),
        "cards": len(cards),
        "prepared": len(prepared),
        "waves": waves_used,
        "max_concurrent_agents": max((len(w) for w in waves_effective), default=0),
        "throughput_factor": round(processed / waves_used, 2) if processed else 0.0,
        "merged": len(merged),
        "auto_reverted": len(auto_reverted),
        "auto_revert_correct": len(auto_reverted) == 0 or all(r.get("revert_commit") for r in auto_reverted),
        "merge_conflicts": len(merge_conflicts),
        "lease_conflicts": len(lease_conflicts),
        "partition_conflicts": len(plan["conflicts"]),
        "conflicts": conflict_total,
        "conflict_rate": round(conflict_total / max(1, len(cards)), 4),
        "skipped": skipped,
        "lease_skipped": [{"card_id": d["card_id"], "agent_id": d["agent_id"]} for d in deferred_lease],
        "policy_digest": engine.digest,
        "tracks": [t.get("track_id") for t in tracks],
        "results": results,
        "other_failed": len(other_failed),
        "duration_ms": round((time.perf_counter() - started) * 1000.0, 1),
    }
    path = _fleet_runs_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True, default=str) + "\n")
    receipt_id = ""
    try:
        from distr.core.trust.receipts import append_receipt

        row = append_receipt("fleet_run", {
            "run_id": run_id, "agents": record["agents"], "cards": record["cards"],
            "waves": record["waves"], "merged": record["merged"],
            "auto_reverted": record["auto_reverted"], "conflicts": record["conflicts"],
            "conflict_rate": record["conflict_rate"], "tracks": record["tracks"],
            "policy_digest": record["policy_digest"],
        })
        receipt_id = str((row or {}).get("receipt_id") or "")
    except Exception:
        receipt_id = ""
    record["receipt_id"] = receipt_id
    return record


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="decisions fleet", description="DecisionsAI fleet orchestration")
    sub = parser.add_subparsers(dest="command", required=True)
    p_plan = sub.add_parser("plan")
    p_plan.add_argument("--root", default=".")
    p_plan.add_argument("--cards", required=True)
    p_plan.add_argument("--agents", type=int, default=10)
    p_plan.add_argument("--json", dest="as_json", action="store_true")
    p_status = sub.add_parser("status")
    p_status.add_argument("--json", dest="as_json", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "status":
        status = fleet_status()
        if args.as_json:
            print(json.dumps(status, default=str))
        else:
            print(f"fleet: runs={status['runs']} latest={status['latest']}")
        return 0
    if args.command == "plan":
        cards = json.loads(Path(args.cards).read_text(encoding="utf-8"))
        if isinstance(cards, dict):
            cards = cards.get("cards") or []
        plan = partition_cards(args.root, cards, agents=args.agents)
        print(json.dumps(plan, default=str) if args.as_json else
              f"fleet plan: {len(cards)} cards → {plan['waves_count']} wave(s), "
              f"max concurrent {plan['max_concurrent']}, conflicts {len(plan['conflicts'])}")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
