"""PF-5.5 nightly profiling, regression bisect and cleanup-ticket generation."""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Callable

NIGHTLY_FLOWS: list[dict[str, str]] = [
    {"id": "incoming_proposal_accept", "name": "Incoming proposal -> accept -> Development thread", "span": "api.incoming.proposal_accept"},
    {"id": "development_chat_turn", "name": "Development chat message -> queue -> worker -> completion", "span": "api.threads.telemetry"},
    {"id": "parallel_chunk_merge", "name": "Parallel WorkItem worktrees -> verifier -> merge gate", "span": "chunk_scheduler.merge_gate"},
    {"id": "incoming_whatsapp_reader", "name": "Incoming WhatsApp workspace load -> reader/draft/proof", "span": "api.incoming.workspace"},
    {"id": "workflow_dispatch", "name": "Workflow/ticket dispatch -> run start -> finalization", "span": "workflow.dispatch"},
    {"id": "trust_scorecard_cached", "name": "Trust Scorecard cached read model", "span": "api.threads.task_trust"},
    {"id": "trust_chain_verify", "name": "Trust receipt chain verification (cached)", "span": "trust.receipts.verify"},
    {"id": "trust_policy_load", "name": "Trust policy pack load (cached)", "span": "trust.policy.load"},
    {"id": "settings_wrapper", "name": "Settings wrapper cached read", "span": "settings.wrapper"},
    {"id": "telemetry_snapshot", "name": "Telemetry snapshot read model", "span": "telemetry.snapshot"},
    {"id": "telemetry_event_load", "name": "Telemetry JSONL incremental load", "span": "telemetry.load_events"},
    {"id": "receipt_list_load", "name": "Receipt ledger cached list load", "span": "receipts.load"},
    {"id": "contract_compile", "name": "Trust contract compile", "span": "trust.contract.compile"},
    {"id": "canonical_execution", "name": "Canonical execution authorization", "span": "canonical_execution.authorize"},
    {"id": "direct_turn_gate", "name": "Direct Development turn execution gate", "span": "development_harness.run_execution"},
    {"id": "proposal_handoff", "name": "Proposal handoff lease queue", "span": "incoming.proposal.handoff"},
    {"id": "team_telegram_ack", "name": "Telegram acknowledgement / command routing", "span": "telegram.command"},
    {"id": "voice_turn_arbiter", "name": "Voice turn arbiter speech boundary", "span": "turn_arbiter.route"},
    {"id": "web_incoming_render", "name": "Incoming workspace keyed DOM render", "span": "frontend.incoming.render"},
    {"id": "web_overview_render", "name": "Sticky Overview keyed DOM render", "span": "frontend.overview.render"},
]


def profile_nightly(
    *,
    limit: int = 20,
    previous: dict[str, Any] | None = None,
    perf_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Profile the top flows from perf spans, supplemented by the 20-flow catalog."""
    from distr.core import perf

    spans = perf.summarize_spans().get("spans") or {}
    by_span: dict[str, dict[str, Any]] = {}
    for name, stats in spans.items():
        if isinstance(stats, dict):
            by_span[str(name)] = stats
    flows: list[dict[str, Any]] = []
    used_spans: set[str] = set()
    ranked_spans = sorted(
        by_span.items(),
        key=lambda item: float(item[1].get("p95_ms") or 0.0),
        reverse=True,
    )
    for span_name, stats in ranked_spans:
        if len(flows) >= limit:
            break
        catalog = next((flow for flow in NIGHTLY_FLOWS if flow["span"] == span_name), None)
        flows.append({
            "id": catalog["id"] if catalog else f"span:{span_name}",
            "name": catalog["name"] if catalog else span_name,
            "span": span_name,
            "source": "traces",
            "count": int(stats.get("count") or 0),
            "p50_ms": float(stats.get("p50_ms") or 0.0),
            "p95_ms": float(stats.get("p95_ms") or 0.0),
            "max_ms": float(stats.get("max_ms") or 0.0),
        })
        used_spans.add(span_name)
    for catalog in NIGHTLY_FLOWS:
        if len(flows) >= limit:
            break
        if any(flow["id"] == catalog["id"] for flow in flows):
            continue
        stats = by_span.get(catalog["span"]) or {}
        flows.append({
            "id": catalog["id"],
            "name": catalog["name"],
            "span": catalog["span"],
            "source": "traces" if stats else "catalog",
            "count": int(stats.get("count") or 0),
            "p50_ms": float(stats.get("p50_ms") or 0.0),
            "p95_ms": float(stats.get("p95_ms") or 0.0),
            "max_ms": float(stats.get("max_ms") or 0.0),
        })
        used_spans.add(catalog["span"])
    regressions: list[dict[str, Any]] = []
    previous_flows = {
        str(item.get("id") or ""): item
        for item in ((previous or {}).get("flows") or [])
        if isinstance(item, dict)
    }
    for flow in flows:
        prior = previous_flows.get(flow["id"])
        if not isinstance(prior, dict):
            continue
        prior_p95 = float(prior.get("p95_ms") or 0.0)
        current_p95 = float(flow.get("p95_ms") or 0.0)
        if prior_p95 > 0 and current_p95 > prior_p95 * 1.5 + 5.0:
            regressions.append({
                "flow_id": flow["id"],
                "name": flow["name"],
                "span": flow["span"],
                "previous_p95_ms": prior_p95,
                "current_p95_ms": current_p95,
                "delta_ms": round(current_p95 - prior_p95, 3),
            })
    report = {
        "schema": 1,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "limit": int(limit),
        "flow_count": len(flows),
        "flows": flows,
        "regressions": regressions,
        "cleanup_tickets": [build_cleanup_ticket(row) for row in regressions],
    }
    return report


def bisect_regression(
    commits: list[str],
    metric_at: Callable[[str], float],
    threshold: float,
) -> str | None:
    """Return the first commit whose metric exceeds threshold (assumes monotonic regression)."""
    items = list(commits)
    if not items:
        return None
    try:
        if float(metric_at(items[-1])) <= float(threshold):
            return None
    except Exception:
        return None
    low, high = 0, len(items) - 1
    while low < high:
        middle = (low + high) // 2
        try:
            value = float(metric_at(items[middle]))
        except Exception:
            value = float("inf")
        if value > float(threshold):
            high = middle
        else:
            low = middle + 1
    return items[low]


def build_cleanup_ticket(regression: dict[str, Any]) -> dict[str, Any]:
    flow = str(regression.get("name") or regression.get("flow_id") or "unknown flow")
    span = str(regression.get("span") or "")
    commit = str(regression.get("commit") or "")
    delta = regression.get("delta_ms")
    current = regression.get("current_p95_ms")
    previous = regression.get("previous_p95_ms")
    evidence_lines = [
        f"flow: {flow}",
        f"span: {span}" if span else "",
        f"commit: {commit}" if commit else "",
        f"p95 before: {previous} ms" if previous is not None else "",
        f"p95 now: {current} ms" if current is not None else "",
        f"delta: {delta} ms" if delta is not None else "",
    ]
    return {
        "title": f"Performance cleanup: {flow} regression",
        "body": "Nightly profiling detected a regression.\n\n" + "\n".join(line for line in evidence_lines if line),
        "labels": ["performance", "cleanup", "nightly-profile"],
        "evidence": {key: value for key, value in regression.items() if value is not None},
        "status": "open",
    }


def write_nightly_report(report: dict[str, Any], path: str | Path) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return target


def write_cleanup_tickets(report: dict[str, Any], path: str | Path) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps(ticket, sort_keys=True) for ticket in report.get("cleanup_tickets") or []]
    target.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
    return target
