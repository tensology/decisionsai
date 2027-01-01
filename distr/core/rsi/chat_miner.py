"""Phase 3 S1 RSI: Conversational & Behavioral Friction Miner.

Read-only (?mode=ro) miner over `chats` and `chat_turn_events` that detects:
1. clarification_tool_drop: assistant asked ?, user replied, 0 tool events ran.
2. premature_promise_stop: turn ran >= 1 tool, assistant ended with unfulfilled promise.
3. user_repetition_frustration: repeated instructions or explicit frustration spikes.

Never embeds raw user quotes or PII in emitted benchmark summaries.
"""

from __future__ import annotations

from collections import defaultdict
from pathlib import Path
import re
import sqlite3
from typing import Any

from distr.core.agent.services.llm.tool_routing import (
    is_clarification_reply,
    is_premature_promise_reply,
)
from distr.core.rsi.miner import DEFAULT_DB_PATH, _is_excluded, _make_cluster, _merge_clusters

_FRUSTRATION_OR_REPEAT_RE = re.compile(
    r"\b(?:i(?:'ve|\s+have)?\s+(?:already\s+)?told\s+you|"
    r"already\s+(?:gave|sent|said|told)|"
    r"fucking|retarded|stupid|useless|broken|"
    r"still\s+not\s+working|didn'?t\s+(?:work|do|finish)|"
    r"only\s+did\s+one|why\s+did(?:n'?t|\s+not)\s+you)\b",
    re.IGNORECASE,
)


def mine_chat_friction_from_db(
    db_path: Path | str = DEFAULT_DB_PATH,
    *,
    recent_turns_limit: int = 500,
) -> list[dict[str, Any]]:
    """Mine conversational & behavioral friction clusters from chats + chat_turn_events (?mode=ro)."""
    p = Path(db_path)
    if not p.is_file():
        return []

    uri = f"file:{p.resolve()}?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "chats" not in tables:
            return []
        has_events = "chat_turn_events" in tables

        rows = con.execute(
            """
            SELECT id, COALESCE(parent_id, id) AS thread_id, title, input, response
            FROM chats
            ORDER BY id DESC
            LIMIT ?
            """,
            (int(recent_turns_limit),),
        ).fetchall()

        turn_ids = [int(r[0]) for r in rows]
        tool_counts: dict[int, int] = defaultdict(int)
        tracked_turns: set[int] = set()
        if has_events and turn_ids:
            placeholders = ",".join("?" for _ in turn_ids)
            ev_rows = con.execute(
                f"SELECT turn_id, event_type FROM chat_turn_events WHERE turn_id IN ({placeholders})",
                turn_ids,
            ).fetchall()
            for tid, ev_type in ev_rows:
                tid_int = int(tid)
                tracked_turns.add(tid_int)
                if "tool" in str(ev_type or "").lower():
                    tool_counts[tid_int] += 1
    finally:
        con.close()

    by_thread: dict[int, list[tuple[int, str, str, str]]] = defaultdict(list)
    for row_id, thread_id, title, user_in, agent_resp in reversed(rows):
        title_s = str(title or "")
        if _is_excluded(title_s):
            continue
        by_thread[int(thread_id)].append(
            (int(row_id), title_s, str(user_in or "").strip(), str(agent_resp or "").strip())
        )

    drop_count = 0
    promise_count = 0
    frustration_count = 0

    for _thread_id, turns in by_thread.items():
        prev_resp = ""
        for tid, _title, user_in, agent_resp in turns:
            tools_ran = tool_counts.get(tid, 0)
            has_turn_trace = tid in tracked_turns

            # 1. clarification_tool_drop: prev assistant asked ?, user replied, 0 tools ran
            if (
                user_in
                and prev_resp
                and has_turn_trace
                and tools_ran == 0
                and is_clarification_reply(user_in, [{"role": "assistant", "content": prev_resp}])
            ):
                drop_count += 1

            # 2. premature_promise_stop: ran tools, then stopped with an unfulfilled promise
            if tools_ran >= 1 and is_premature_promise_reply(agent_resp):
                promise_count += 1

            # 3. user_repetition_frustration: repeated instruction or frustration cue
            if user_in and _FRUSTRATION_OR_REPEAT_RE.search(user_in):
                frustration_count += 1

            prev_resp = agent_resp

    raw_clusters: list[dict[str, Any]] = []
    if drop_count > 0:
        raw_clusters.append(
            _make_cluster(
                family="conversational_routing",
                failure_class="clarification_tool_drop",
                tool_or_module="tool_routing.detect_request_type",
                observed_calls=drop_count,
                observed_seconds=float(drop_count * 25),
                target_calls=0,
                target_seconds=2.0,
                occurrences=drop_count,
                severity_weight=4.5,
                repro_trace_summary=(
                    f"Detected {drop_count} clarification-reply turn(s) where assistant asked a question "
                    "and the user's answer ran with 0 tool calls."
                ),
                suggested_surface="routing:tool_routing",
            )
        )
    if promise_count > 0:
        raw_clusters.append(
            _make_cluster(
                family="agent_execution",
                failure_class="premature_promise_stop",
                tool_or_module="openai_compat.tool_loop",
                observed_calls=promise_count,
                observed_seconds=float(promise_count * 45),
                target_calls=0,
                target_seconds=2.0,
                occurrences=promise_count,
                severity_weight=4.5,
                repro_trace_summary=(
                    f"Detected {promise_count} turn(s) where the agent ran tools and then stopped "
                    "with an unfulfilled future-action promise."
                ),
                suggested_surface="llm:openai_compat",
            )
        )
    if frustration_count > 0:
        raw_clusters.append(
            _make_cluster(
                family="user_experience",
                failure_class="user_repetition_frustration",
                tool_or_module="agent.conversation_continuity",
                observed_calls=frustration_count,
                observed_seconds=float(frustration_count * 30),
                target_calls=0,
                target_seconds=2.0,
                occurrences=frustration_count,
                severity_weight=4.0,
                repro_trace_summary=(
                    f"Detected {frustration_count} recent turn(s) with user repetition or frustration signals."
                ),
                suggested_surface="agent:anaphora_and_prompt",
            )
        )
    return _merge_clusters(raw_clusters)
