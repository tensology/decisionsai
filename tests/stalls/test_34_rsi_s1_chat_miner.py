"""Phase 3 S1 RSI tests: Conversational & Behavioral Friction Miner.

Verifies read-only (?mode=ro) mining of chats + chat_turn_events for:
1. clarification_tool_drop (assistant asks ?, user replies, 0 tool events run).
2. premature_promise_stop (turn runs >= 1 tool, assistant ends with unfulfilled promise).
3. user_repetition_frustration (repeated user instruction or frustration spike).
4. Protected-zone / EXCLUDE_PATTERNS filtering and zero PII/raw-quote leakage.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path


def _seed_chat_db(db_path: Path) -> None:
    con = sqlite3.connect(str(db_path))
    try:
        con.execute(
            """
            CREATE TABLE chats (
                id INTEGER PRIMARY KEY,
                parent_id INTEGER,
                title TEXT,
                input TEXT,
                response TEXT,
                created_date TEXT
            )
            """
        )
        con.execute(
            """
            CREATE TABLE chat_turn_events (
                id INTEGER PRIMARY KEY,
                chat_id INTEGER,
                turn_id INTEGER,
                event_type TEXT,
                status TEXT,
                title TEXT
            )
            """
        )
        # Thread 2565 reproducing turns 7511-7517 (with synthetic PII that must never leak)
        turns = [
            (7511, 2565, "Protocol", "It's in my clipboard for alice@example.com.", "What date should Day 1 start (YYYY-MM-DD)?", "2027-01-01 16:08:32"),
            (7512, 2565, "Protocol", "I told you it's the 4th of January.", "Noted properly. What's on the agenda?", "2027-01-01 16:08:53"),
            (7513, 2565, "Protocol", "Dude, loop the fucking protocol in my clipboard.", "What date should Day 1 start (YYYY-MM-DD)?", "2027-01-01 16:09:13"),
            (7514, 2565, "Protocol", "I've already told you it's the 4th of January.", "Fair enough, what do you need?", "2027-01-01 16:09:27"),
            (7515, 2565, "Protocol", "You're fucking retarded.", "Ouch.", "2027-01-01 16:09:45"),
            (7517, 2565, "Protocol", "Implement it into my Google Calendar.", "Batch creation works. Let me push all 13 week batches.", "2027-01-01 16:24:42"),
            # Protected/excluded thread (stripe payments) must be ignored
            (8001, 9999, "Stripe payments", "Charge card", "What amount?", "2027-01-01 17:00:00"),
            (8002, 9999, "Stripe payments", "I told you $100", "Okay.", "2027-01-01 17:00:10"),
        ]
        con.executemany(
            "INSERT INTO chats (id, parent_id, title, input, response, created_date) VALUES (?, ?, ?, ?, ?, ?)",
            turns,
        )
        events = [
            (1, 2565, 7511, "tool_completed", "completed", "Clipboard Action"),
            (2, 2565, 7512, "synthesis_started", "running", "Preparing"),
            (3, 2565, 7513, "tool_completed", "completed", "Clipboard Action"),
            (4, 2565, 7514, "synthesis_started", "running", "Preparing"),
            (5, 2565, 7517, "tool_completed", "completed", "Google Workspace"),
        ]
        con.executemany(
            "INSERT INTO chat_turn_events (id, chat_id, turn_id, event_type, status, title) VALUES (?, ?, ?, ?, ?, ?)",
            events,
        )
        con.commit()
    finally:
        con.close()


def test_chat_miner_detects_all_three_behavioral_classes_and_redacts_pii(tmp_path: Path) -> None:
    from distr.core.rsi.chat_miner import mine_chat_friction_from_db

    db_path = tmp_path / "settings.db"
    _seed_chat_db(db_path)

    clusters = mine_chat_friction_from_db(db_path)
    assert clusters
    classes = {c["failure_class"] for c in clusters}
    assert "clarification_tool_drop" in classes
    assert "premature_promise_stop" in classes
    assert "user_repetition_frustration" in classes

    drop = next(c for c in clusters if c["failure_class"] == "clarification_tool_drop")
    assert drop["observed_calls"] >= 2  # turns 7512 and 7514 (stripe 8002 excluded)

    promise = next(c for c in clusters if c["failure_class"] == "premature_promise_stop")
    assert promise["observed_calls"] == 1  # turn 7517

    frust = next(c for c in clusters if c["failure_class"] == "user_repetition_frustration")
    assert frust["observed_calls"] >= 2

    # Zero raw PII or profanity/quote leakage in serialized clusters
    serialized = json.dumps(clusters)
    assert "alice@example.com" not in serialized
    assert "retarded" not in serialized
    assert "Stripe" not in serialized


def test_mine_friction_clusters_includes_chat_friction_from_db(tmp_path: Path) -> None:
    from distr.core.rsi.miner import mine_friction_clusters

    db_path = tmp_path / "settings.db"
    _seed_chat_db(db_path)

    clusters = mine_friction_clusters(log_path=None, db_path=db_path)
    classes = {c["failure_class"] for c in clusters}
    assert "clarification_tool_drop" in classes
    assert "premature_promise_stop" in classes
    assert "user_repetition_frustration" in classes
