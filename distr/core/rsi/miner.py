"""Layer 1 RSI: Automatic Friction-to-Eval Miner.

Read-only collector that mines launcher.log tool bursts and auto_workflow_runs
stall/handoff records into ranked, redacted benchmark JSON specs.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime
import json
import os
from pathlib import Path
import re
import sqlite3
from typing import Any

from distr.core.mempalace.selfimprove import config as si_config
from distr.core.mempalace.selfimprove.redact import redact

DEFAULT_RSI_DIR = Path.home() / ".decisions" / "self-improve" / "rsi"
DEFAULT_BENCHMARKS_DIR = DEFAULT_RSI_DIR / "benchmarks"
DEFAULT_LOG_PATH = Path.home() / ".decisions" / "logs" / "launcher.log"
DEFAULT_DB_PATH = Path(__file__).resolve().parents[3] / "db" / "settings.db"

_PROTECTED_PATTERNS = [
    r"#539\b|\bticket[_ -]?539\b",
    r"\bread_aloud\b|\btts\b|\bvoice[_ -]?(?:state|greeting|playback)\b",
    r"/api/speech/inject|\bspeech_inject\b",
    r"\bwelcome[_ -]?greeting\b|\binitiative\b",
]
_EXCLUDE_RES = [re.compile(p, re.I) for p in (*si_config.EXCLUDE_PATTERNS, *_PROTECTED_PATTERNS)]

_TOOL_LINE_PREFIX = re.compile(
    r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3})\s+-\s+\S+\s+-\s+\S+\s+-\s+"
    r"\[agent_tool\]\s+chat_id=(\S+)\s+tool=(\S+)\s+status=(\S+)\s+instruction=(.*?)\s+arguments="
)
_UNKNOWN_ACTION_RE = re.compile(r"Unknown action|Invalid arguments|validation error", re.I)
_MATCHED_EMAIL_RE = re.compile(
    r"Matched\s+(\d+)\s+email\(s\);\s+reading the most recent match\.\s+Message ID:\s*(\S+)", re.I
)
_EMPTY_MAIL_RE = re.compile(r'"emails"\s*:\s*\[\]')
_SLUG_RE = re.compile(r"[^a-z0-9]+")


@dataclass(frozen=True)
class ToolEvent:
    ts: float
    chat_id: str
    tool: str
    action: str
    status: str
    instruction: str
    result_head: str


def _is_excluded(text: str, *, ticket_id: int | None = None) -> bool:
    if ticket_id == 539:
        return True
    if not text:
        return False
    normalized = text.replace("_", " ").replace("-", " ")
    return any(rx.search(text) or rx.search(normalized) for rx in _EXCLUDE_RES)


def _slug(value: str) -> str:
    return _SLUG_RE.sub("_", value.lower()).strip("_") or "item"


def _parse_tool_line(line: str) -> ToolEvent | None:
    if "[agent_tool]" not in line:
        return None
    m = _TOOL_LINE_PREFIX.match(line)
    if not m:
        return None
    ts_str, chat_id, raw_tool, status, instruction = m.groups()
    try:
        ts = datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S,%f").timestamp()
    except ValueError:
        return None

    args_pos = m.end()
    args: dict[str, Any] = {}
    rest = line[args_pos:]
    try:
        parsed, end_idx = json.JSONDecoder().raw_decode(rest)
        if isinstance(parsed, dict):
            args = parsed
        tail = rest[end_idx:]
    except Exception:
        tail = rest

    res_marker = " result="
    res_idx = tail.find(res_marker)
    result_head = tail[res_idx + len(res_marker) : res_idx + len(res_marker) + 280] if res_idx >= 0 else ""

    eff_tool = raw_tool
    eff_action = str(args.get("action") or "").strip()
    if raw_tool == "call_domain_tool" and args.get("tool_name"):
        eff_tool = str(args["tool_name"]).strip()
        inner = args.get("arguments") or args.get("params") or {}
        if isinstance(inner, dict):
            eff_action = str(inner.get("action") or "").strip()

    if _is_excluded(f"{raw_tool} {eff_tool} {eff_action} {instruction}"):
        return None
    return ToolEvent(
        ts=ts,
        chat_id=chat_id,
        tool=eff_tool,
        action=eff_action,
        status=status,
        instruction=instruction[:120],
        result_head=result_head,
    )


def _group_sessions(events: list[ToolEvent], session_gap_seconds: float = 1800.0) -> list[list[ToolEvent]]:
    by_chat: dict[str, list[ToolEvent]] = defaultdict(list)
    for ev in events:
        by_chat[ev.chat_id].append(ev)
    sessions: list[list[ToolEvent]] = []
    for chat_events in by_chat.values():
        chat_events.sort(key=lambda e: e.ts)
        cur: list[ToolEvent] = []
        for ev in chat_events:
            if cur and (ev.ts - cur[-1].ts) > session_gap_seconds:
                sessions.append(cur)
                cur = [ev]
            else:
                cur.append(ev)
        if cur:
            sessions.append(cur)
    return sessions


def _tool_label(tool: str, action: str) -> str:
    return f"{tool}.{action}" if action else tool


def _make_cluster(
    *,
    family: str,
    failure_class: str,
    tool_or_module: str,
    observed_calls: int,
    observed_seconds: float,
    target_calls: int,
    target_seconds: float,
    occurrences: int,
    severity_weight: float,
    repro_trace_summary: str,
    suggested_surface: str,
) -> dict[str, Any]:
    obs_sec = round(max(observed_seconds, 1.0), 2)
    impact = round(occurrences * obs_sec * severity_weight, 2)
    return {
        "id": f"rsi_{_slug(failure_class)}_{_slug(tool_or_module)}",
        "family": family,
        "failure_class": failure_class,
        "tool_or_module": tool_or_module,
        "occurrences": occurrences,
        "observed_calls": observed_calls,
        "observed_seconds": obs_sec,
        "target_calls": max(1, target_calls),
        "target_seconds": round(max(0.5, target_seconds), 2),
        "impact_score": impact,
        "repro_trace_summary": redact(repro_trace_summary),
        "suggested_surface": suggested_surface,
    }


def _merge_clusters(raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for item in raw:
        cid = item["id"]
        if cid not in merged:
            merged[cid] = dict(item)
            continue
        cur = merged[cid]
        cur["occurrences"] += item["occurrences"]
        cur["observed_calls"] += item["observed_calls"]
        cur["observed_seconds"] = round(cur["observed_seconds"] + item["observed_seconds"], 2)
        cur["impact_score"] = round(cur["impact_score"] + item["impact_score"], 2)
        if item["impact_score"] > cur.get("_peak", 0.0):
            cur["repro_trace_summary"] = item["repro_trace_summary"]
            cur["_peak"] = item["impact_score"]
    result = []
    for item in merged.values():
        item.pop("_peak", None)
        result.append(item)
    result.sort(key=lambda c: (-c["impact_score"], c["id"]))
    return result


def mine_tool_friction_from_log(log_path: Path | str = DEFAULT_LOG_PATH) -> list[dict[str, Any]]:
    """Mine high-leverage tool friction clusters from launcher.log (read-only)."""
    p = Path(log_path)
    if not p.is_file():
        return []
    events: list[ToolEvent] = []
    with p.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            ev = _parse_tool_line(line)
            if ev is not None:
                events.append(ev)

    raw_clusters: list[dict[str, Any]] = []
    for sess in _group_sessions(events):
        # 1. unknown_action_loop: >= 2 failed calls with Unknown action / validation error
        unknown_groups: dict[str, list[ToolEvent]] = defaultdict(list)
        for ev in sess:
            if ev.status == "failed" and _UNKNOWN_ACTION_RE.search(ev.result_head):
                unknown_groups[_tool_label(ev.tool, ev.action)].append(ev)
        for label, evs in unknown_groups.items():
            if len(evs) >= 2:
                span = max((evs[-1].ts - evs[0].ts), float(len(evs) * 5))
                summary = f"Session hit {len(evs)}x unknown/invalid action on {label}."
                raw_clusters.append(
                    _make_cluster(
                        family="tool_contract",
                        failure_class="unknown_action_loop",
                        tool_or_module=label,
                        observed_calls=len(evs),
                        observed_seconds=span,
                        target_calls=1,
                        target_seconds=2.0,
                        occurrences=len(evs),
                        severity_weight=4.0,
                        repro_trace_summary=summary,
                        suggested_surface=f"tool_schema:{evs[0].tool}",
                    )
                )

        # 2. blind_repeat_lookup: >= 3 calls returning repeated top match or empty emails[]
        blind_groups: dict[str, list[ToolEvent]] = defaultdict(list)
        for ev in sess:
            if _MATCHED_EMAIL_RE.search(ev.result_head) or _EMPTY_MAIL_RE.search(ev.result_head):
                blind_groups[_tool_label(ev.tool, ev.action)].append(ev)
        for label, evs in blind_groups.items():
            if len(evs) >= 3:
                span = max((evs[-1].ts - evs[0].ts), float(len(evs) * 4))
                empty_cnt = sum(1 for e in evs if _EMPTY_MAIL_RE.search(e.result_head))
                summary = (
                    f"Session ran {len(evs)}x {label} "
                    f"({empty_cnt} empty responses, {len(evs) - empty_cnt} truncated single-match reads)."
                )
                raw_clusters.append(
                    _make_cluster(
                        family="tool_lookup",
                        failure_class="blind_repeat_lookup",
                        tool_or_module=label,
                        observed_calls=len(evs),
                        observed_seconds=span,
                        target_calls=1,
                        target_seconds=3.0,
                        occurrences=len(evs),
                        severity_weight=3.0,
                        repro_trace_summary=summary,
                        suggested_surface=f"tool_impl:{evs[0].tool}",
                    )
                )

        # 3. slow_serial_tool: repeated calls on same tool with >= 10s gap (<= 120s)
        by_label: dict[str, list[ToolEvent]] = defaultdict(list)
        for ev in sess:
            by_label[_tool_label(ev.tool, ev.action)].append(ev)
        for label, evs in by_label.items():
            slow_gaps = [
                evs[i].ts - evs[i - 1].ts
                for i in range(1, len(evs))
                if 10.0 <= (evs[i].ts - evs[i - 1].ts) <= 120.0
            ]
            if slow_gaps:
                total_gap = sum(slow_gaps)
                summary = (
                    f"{label} incurred {len(slow_gaps)} slow serial call gap(s) "
                    f"(max {max(slow_gaps):.1f}s, total {total_gap:.1f}s)."
                )
                raw_clusters.append(
                    _make_cluster(
                        family="tool_latency",
                        failure_class="slow_serial_tool",
                        tool_or_module=label,
                        observed_calls=len(slow_gaps) + 1,
                        observed_seconds=total_gap,
                        target_calls=1,
                        target_seconds=3.0,
                        occurrences=len(slow_gaps),
                        severity_weight=2.0,
                        repro_trace_summary=summary,
                        suggested_surface=f"tool_perf:{evs[0].tool}",
                    )
                )

        # 4. tool_burst_bloat: >= 10 tool calls in one session within 25 minutes
        span_s = sess[-1].ts - sess[0].ts if len(sess) > 1 else 0.0
        if len(sess) >= 10 and span_s <= 1800.0:
            top_tool, top_count = Counter(ev.tool for ev in sess).most_common(1)[0]
            summary = (
                f"Single chat session executed {len(sess)} tool calls over {span_s:.0f}s "
                f"(dominant tool: {top_tool} with {top_count} calls)."
            )
            raw_clusters.append(
                _make_cluster(
                    family="orchestration_efficiency",
                    failure_class="tool_burst_bloat",
                    tool_or_module=top_tool,
                    observed_calls=len(sess),
                    observed_seconds=max(span_s, float(len(sess) * 3)),
                    target_calls=max(2, len(sess) // 5),
                    target_seconds=min(30.0, max(5.0, span_s / 5.0)),
                    occurrences=1,
                    severity_weight=2.5,
                    repro_trace_summary=summary,
                    suggested_surface=f"tool_suite:{top_tool}",
                )
            )

    return _merge_clusters(raw_clusters)


def mine_workflow_friction_from_db(db_path: Path | str = DEFAULT_DB_PATH) -> list[dict[str, Any]]:
    """Mine workflow stall & missing-handoff clusters from SQLite (?mode=ro)."""
    p = Path(db_path)
    if not p.is_file():
        return []
    uri = f"file:{p.resolve()}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "auto_workflow_runs" not in tables:
            return []
        rows = con.execute(
            "SELECT id, ticket_id, status, run_data FROM auto_workflow_runs WHERE run_data IS NOT NULL"
        ).fetchall()
    finally:
        con.close()

    stall_counts: Counter[str] = Counter()
    handoff_counts: Counter[str] = Counter()
    for _run_id, ticket_id, _status, raw_data in rows:
        try:
            data = json.loads(raw_data) if isinstance(raw_data, str) else {}
        except Exception:
            continue
        if not isinstance(data, dict):
            continue
        meta_text = " ".join(
            str(data.get(k) or "") for k in ("project_name", "workflow_name", "board_name", "ticket_title")
        )
        if _is_excluded(meta_text, ticket_id=ticket_id):
            continue

        stall_state = data.get("autonomous_stall_recovery") or {}
        for entry in (stall_state.get("audit") or []) if isinstance(stall_state, dict) else []:
            if not isinstance(entry, dict):
                continue
            step_name = str(entry.get("step_name") or "")
            stall_type = str(entry.get("stall_type") or "unknown_stall")
            if _is_excluded(f"{step_name} {stall_type}", ticket_id=ticket_id):
                continue
            stall_counts[stall_type] += 1

        repairs = data.get("missing_field_repair_counts") or {}
        if isinstance(repairs, dict):
            for step_name, count in repairs.items():
                if _is_excluded(str(step_name), ticket_id=ticket_id):
                    continue
                if isinstance(count, int) and count > 0:
                    handoff_counts[str(step_name)] += count

    raw_clusters: list[dict[str, Any]] = []
    for stall_type, count in stall_counts.items():
        raw_clusters.append(
            _make_cluster(
                family="workflow_recovery",
                failure_class="workflow_stall_loop",
                tool_or_module=stall_type,
                observed_calls=count,
                observed_seconds=float(count * 60),
                target_calls=0,
                target_seconds=5.0,
                occurrences=count,
                severity_weight=3.5,
                repro_trace_summary=f"Workflow stall audit recorded {count}x '{stall_type}' events.",
                suggested_surface="workflow:stall_recovery",
            )
        )
    for step_name, count in handoff_counts.items():
        raw_clusters.append(
            _make_cluster(
                family="workflow_handoff",
                failure_class="missing_handoff_field",
                tool_or_module=step_name,
                observed_calls=count,
                observed_seconds=float(count * 30),
                target_calls=0,
                target_seconds=2.0,
                occurrences=count,
                severity_weight=3.0,
                repro_trace_summary=f"Workflow step '{step_name}' needed {count}x missing-field handoff repair(s).",
                suggested_surface="workflow:handoff_template",
            )
        )
    return _merge_clusters(raw_clusters)


def mine_friction_clusters(
    *,
    log_path: Path | str | None = DEFAULT_LOG_PATH,
    db_path: Path | str | None = DEFAULT_DB_PATH,
) -> list[dict[str, Any]]:
    """Run both read-only miners and return globally ranked friction clusters."""
    clusters: list[dict[str, Any]] = []
    if log_path is not None:
        clusters.extend(mine_tool_friction_from_log(log_path))
    if db_path is not None:
        clusters.extend(mine_workflow_friction_from_db(db_path))
        from distr.core.rsi.chat_miner import mine_chat_friction_from_db

        clusters.extend(mine_chat_friction_from_db(db_path))
    clusters.sort(key=lambda c: (-c["impact_score"], c["id"]))
    return clusters


def export_mined_benchmarks(
    clusters: list[dict[str, Any]],
    *,
    out_dir: Path | str = DEFAULT_BENCHMARKS_DIR,
    dry_run: bool = False,
) -> list[str]:
    """Write deterministic benchmark JSON specs to out_dir unless dry_run=True."""
    target = Path(out_dir)
    planned: list[str] = []
    if not dry_run and clusters:
        target.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(target, 0o700)
        except OSError:
            pass
    for idx, cluster in enumerate(clusters, start=1):
        out_path = target / f"{idx:03d}_{cluster['id']}.json"
        planned.append(str(out_path))
        if not dry_run:
            out_path.write_text(json.dumps(cluster, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return planned
