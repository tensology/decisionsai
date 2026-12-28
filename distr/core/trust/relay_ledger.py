"""Cost-per-Verified-Ticket Ledger & Relay Scorecard (Relay Engine Phase 3).

Persists per-ticket Relay Engine execution economics in a lightweight SQLite WAL
database (``~/.decisions/relay_ledger.db``):
- Layer 1 (Frontier Architect), Layer 2 (Cheap/Local Swarm), and Layer 3
  (Conditional Frontier Polish) token counts and estimated USD cost.
- Comparison against an all-frontier single-model baseline to compute real
  dollar and percentage savings per verified ticket.
- Polish-skip rate, Blind Verifier catch rate, and verified first-pass rate,
  joined with ``calibrated_thresholds_for_project()`` for the live scorecard.
"""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path
from typing import Any

DEFAULT_USD_PER_1M_TOKENS: dict[str, float] = {
    "layer1_architect": 10.00,
    "layer2_swarm": 0.40,
    "layer3_polish": 10.00,
    "frontier_baseline": 10.00,
}


def default_relay_ledger_db() -> Path:
    override = (os.environ.get("DECISIONS_RELAY_LEDGER_DB") or "").strip()
    if override:
        return Path(override).expanduser().resolve()
    return Path.home() / ".decisions" / "relay_ledger.db"


def estimate_relay_cost(
    tokens_by_layer: dict[str, Any] | None,
    *,
    rates: dict[str, float] | None = None,
) -> dict[str, float]:
    """Compute per-layer USD cost and savings vs. running all tokens on a frontier model."""
    r = dict(DEFAULT_USD_PER_1M_TOKENS)
    if rates:
        r.update({k: float(v) for k, v in rates.items()})

    toks = tokens_by_layer or {}
    l1 = max(0, int(toks.get("layer1_architect") or 0))
    l2 = max(0, int(toks.get("layer2_swarm") or 0))
    l3 = max(0, int(toks.get("layer3_polish") or 0))
    total_tokens = l1 + l2 + l3

    l1_usd = (l1 / 1_000_000.0) * r["layer1_architect"]
    l2_usd = (l2 / 1_000_000.0) * r["layer2_swarm"]
    l3_usd = (l3 / 1_000_000.0) * r["layer3_polish"]
    total_usd = l1_usd + l2_usd + l3_usd
    frontier_usd = (total_tokens / 1_000_000.0) * r["frontier_baseline"]
    saved_usd = max(0.0, frontier_usd - total_usd)
    savings_pct = (saved_usd / frontier_usd * 100.0) if frontier_usd > 0 else 0.0

    return {
        "layer1_usd": round(l1_usd, 6),
        "layer2_usd": round(l2_usd, 6),
        "layer3_usd": round(l3_usd, 6),
        "total_usd": round(total_usd, 6),
        "frontier_baseline_usd": round(frontier_usd, 6),
        "saved_usd": round(saved_usd, 6),
        "savings_pct": round(savings_pct, 2),
    }


class RelayCostLedger:
    """SQLite WAL store for per-ticket Relay Engine cost and verification outcomes."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        self.path = Path(db_path).expanduser().resolve() if db_path else default_relay_ledger_db()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.path), timeout=30.0)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS relay_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                project_key TEXT NOT NULL,
                ticket_id TEXT NOT NULL,
                chat_id TEXT NOT NULL DEFAULT '',
                tier TEXT NOT NULL DEFAULT 'T2',
                status TEXT NOT NULL DEFAULT 'completed',
                layer1_tokens INTEGER NOT NULL DEFAULT 0,
                layer2_tokens INTEGER NOT NULL DEFAULT 0,
                layer3_tokens INTEGER NOT NULL DEFAULT 0,
                layer1_usd REAL NOT NULL DEFAULT 0.0,
                layer2_usd REAL NOT NULL DEFAULT 0.0,
                layer3_usd REAL NOT NULL DEFAULT 0.0,
                total_usd REAL NOT NULL DEFAULT 0.0,
                frontier_baseline_usd REAL NOT NULL DEFAULT 0.0,
                saved_usd REAL NOT NULL DEFAULT 0.0,
                wall_ms INTEGER NOT NULL DEFAULT 0,
                polish_policy TEXT NOT NULL DEFAULT 'skip',
                blind_verdict TEXT NOT NULL DEFAULT 'skipped',
                verified_first_pass INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL
            )
            """
        )
        self.conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_relay_runs_project ON relay_runs(project_key, created_at DESC)"
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "RelayCostLedger":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def record_run(
        self,
        *,
        project_key: str,
        ticket_id: str,
        chat_id: str | int = "",
        tier: str = "T2",
        status: str = "completed",
        tokens_by_layer: dict[str, Any] | None = None,
        wall_ms: int = 0,
        polish_policy: str = "skip",
        blind_verdict: str = "skipped",
        verified_first_pass: bool = False,
        rates: dict[str, float] | None = None,
    ) -> int:
        toks = tokens_by_layer or {}
        l1 = max(0, int(toks.get("layer1_architect") or 0))
        l2 = max(0, int(toks.get("layer2_swarm") or 0))
        l3 = max(0, int(toks.get("layer3_polish") or 0))
        costs = estimate_relay_cost(
            {"layer1_architect": l1, "layer2_swarm": l2, "layer3_polish": l3},
            rates=rates,
        )
        cur = self.conn.execute(
            """
            INSERT INTO relay_runs(
                project_key, ticket_id, chat_id, tier, status,
                layer1_tokens, layer2_tokens, layer3_tokens,
                layer1_usd, layer2_usd, layer3_usd, total_usd,
                frontier_baseline_usd, saved_usd,
                wall_ms, polish_policy, blind_verdict, verified_first_pass, created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(project_key or "default").strip().lower(),
                str(ticket_id or "").strip(),
                str(chat_id or "").strip(),
                str(tier or "T2").strip().upper(),
                str(status or "completed").strip().lower(),
                l1,
                l2,
                l3,
                costs["layer1_usd"],
                costs["layer2_usd"],
                costs["layer3_usd"],
                costs["total_usd"],
                costs["frontier_baseline_usd"],
                costs["saved_usd"],
                max(0, int(wall_ms)),
                str(polish_policy or "skip").strip().lower(),
                str(blind_verdict or "skipped").strip().lower(),
                1 if verified_first_pass else 0,
                time.time(),
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid or 0)

    def record_pipeline_result(
        self,
        result: dict[str, Any],
        *,
        project_key: str,
        ticket_id: str,
        chat_id: str | int = "",
        tier: str = "T2",
        wall_ms: int = 0,
        rates: dict[str, float] | None = None,
    ) -> int:
        """Record an output dict returned by ``run_relay_pipeline()``."""
        if result.get("status") == "staged" or "receipt" in result:
            raise ValueError("Adaptive charges are recorded by RelayBudget, not token estimates")
        polish_decision = result.get("polish_decision") or result.get("polish_policy") or {}
        polish_policy = str(polish_decision.get("policy") or "skip").strip().lower()
        merge = result.get("merge") or {}
        blind_verdict = str(
            (merge.get("blind_verdict") or {}).get("verdict")
            if isinstance(merge.get("blind_verdict"), dict)
            else merge.get("blind_verdict") or "unbroken" if result.get("ok") else "broken"
        ).strip().lower()

        # First-pass verified when ok and zero repair retries were needed on any shard.
        l2 = result.get("layer2") or {}
        l2_results = l2.get("results") or []
        had_repairs = any(int(r.get("repair_attempts") or 0) > 0 for r in l2_results if isinstance(r, dict))
        verified_first_pass = bool(result.get("ok")) and not had_repairs

        return self.record_run(
            project_key=project_key,
            ticket_id=ticket_id,
            chat_id=chat_id,
            tier=tier,
            status=str(result.get("status") or ("completed" if result.get("ok") else "failed")),
            tokens_by_layer=result.get("tokens_by_layer") or {},
            wall_ms=wall_ms,
            polish_policy=polish_policy,
            blind_verdict=blind_verdict,
            verified_first_pass=verified_first_pass,
            rates=rates,
        )

    def recent_runs(self, project_key: str, *, limit: int = 20) -> list[dict[str, Any]]:
        pkey = str(project_key or "default").strip().lower()
        rows = self.conn.execute(
            """
            SELECT * FROM relay_runs
            WHERE project_key = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (pkey, max(1, min(200, int(limit)))),
        ).fetchall()
        return [dict(r) for r in rows]

    def project_scorecard(
        self,
        project_key: str,
        *,
        window: int = 100,
        autonomy_db_path: str | None = None,
    ) -> dict[str, Any]:
        """Compute per-project verified cost, savings, polish-skip rate, and calibration."""
        pkey = str(project_key or "default").strip().lower()
        rows = self.conn.execute(
            """
            SELECT * FROM relay_runs
            WHERE project_key = ?
            ORDER BY id DESC
            LIMIT ?
            """,
            (pkey, max(1, int(window))),
        ).fetchall()

        total_tickets = len(rows)
        verified_rows = [r for r in rows if str(r["status"]) == "completed"]
        verified_tickets = len(verified_rows)
        first_pass_count = sum(1 for r in rows if int(r["verified_first_pass"]) == 1)
        skip_count = sum(1 for r in rows if str(r["polish_policy"]) == "skip")
        blind_checked = [r for r in rows if str(r["blind_verdict"]) in {"unbroken", "broken", "uncertain"}]
        blind_catches = sum(1 for r in blind_checked if str(r["blind_verdict"]) == "broken")

        l1_tokens = sum(int(r["layer1_tokens"]) for r in rows)
        l2_tokens = sum(int(r["layer2_tokens"]) for r in rows)
        l3_tokens = sum(int(r["layer3_tokens"]) for r in rows)
        total_tokens = l1_tokens + l2_tokens + l3_tokens

        total_usd = sum(float(r["total_usd"]) for r in rows)
        frontier_usd = sum(float(r["frontier_baseline_usd"]) for r in rows)
        saved_usd = max(0.0, frontier_usd - total_usd)
        savings_pct = (saved_usd / frontier_usd * 100.0) if frontier_usd > 0 else 0.0
        avg_cost_verified = (total_usd / verified_tickets) if verified_tickets > 0 else 0.0
        avg_wall_ms = (sum(int(r["wall_ms"]) for r in rows) / total_tickets) if total_tickets > 0 else 0.0

        by_tier: dict[str, int] = {}
        by_policy: dict[str, int] = {}
        for r in rows:
            t = str(r["tier"] or "T2")
            p = str(r["polish_policy"] or "skip")
            by_tier[t] = by_tier.get(t, 0) + 1
            by_policy[p] = by_policy.get(p, 0) + 1

        calibration: dict[str, Any] = {}
        try:
            from distr.core.laya_calibration import calibrated_thresholds_for_project

            calibration = calibrated_thresholds_for_project(
                pkey,
                autonomy_db_path=autonomy_db_path,
            )
        except Exception:
            calibration = {"project_key": pkey, "calibration_state": "baseline"}

        observations = []
        if autonomy_db_path:
            from .earned_autonomy import EarnedAutonomyStore
            with EarnedAutonomyStore(autonomy_db_path) as store:
                observations = store.history(str(project_key), window=window)

        return {
            "verified_history": observations,
            "project_key": pkey,
            "window": int(window),
            "total_tickets": total_tickets,
            "verified_tickets": verified_tickets,
            "verified_first_pass_count": first_pass_count,
            "verified_first_pass_rate": round((first_pass_count / total_tickets * 100.0), 2) if total_tickets else 0.0,
            "total_tokens": total_tokens,
            "tokens_by_layer": {
                "layer1_architect": l1_tokens,
                "layer2_swarm": l2_tokens,
                "layer3_polish": l3_tokens,
            },
            "total_usd": round(total_usd, 6),
            "frontier_baseline_usd": round(frontier_usd, 6),
            "estimated_savings_usd": round(saved_usd, 6),
            "estimated_savings_pct": round(savings_pct, 2),
            "avg_cost_per_verified_ticket_usd": round(avg_cost_verified, 6),
            "polish_skip_rate": round((skip_count / total_tickets * 100.0), 2) if total_tickets else 0.0,
            "blind_verifier_catch_rate": round((blind_catches / len(blind_checked) * 100.0), 2) if blind_checked else 0.0,
            "avg_wall_ms": round(avg_wall_ms, 1),
            "by_tier": by_tier,
            "by_polish_policy": by_policy,
            "calibration": calibration,
        }
