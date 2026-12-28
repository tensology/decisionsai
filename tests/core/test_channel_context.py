"""Tests for channel-prioritized thread context across Telegram, Remote App, and Desktop."""

from __future__ import annotations

import json
from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.channel_context import END_MARKER, MARKER, refresh_channel_context
from distr.core.db import Base, Chat


def _make_session_ctx():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    parent = Chat(id=100, title="Main Agent", input="", response="")
    db.add(parent)
    # 2 Telegram gym turns
    db.add(Chat(
        parent_id=100,
        input="Redesign my backyard gym with bamboo slats and shade cloth",
        response="Sent the outdoor gym redesign.",
        params=json.dumps({"source_platform": "telegram"}),
    ))
    db.add(Chat(
        parent_id=100,
        input="Fix the roof beams on the Wendy house",
        response="Updated the roof beams.",
        params=json.dumps({"source_platform": "telegram"}),
    ))
    # 1 Remote App turn
    db.add(Chat(
        parent_id=100,
        input="Check my calendar from the phone",
        response="You have nothing on the calendar tonight.",
        params=json.dumps({"source_platform": "remote"}),
    ))
    # 40 Desktop voice turns afterward (would normally push Telegram completely out of window)
    for i in range(40):
        db.add(Chat(
            parent_id=100,
            input=f"Desktop voice chatter turn {i} about Hayley Williams concerts",
            response=f"Desktop reply {i}",
            params=json.dumps({}),
        ))
    db.commit()

    @contextmanager
    def _ctx():
        yield db

    return _ctx, db


def test_telegram_turn_prioritizes_telegram_thread_over_40_desktop_turns(monkeypatch):
    ctx, db = _make_session_ctx()
    monkeypatch.setattr("distr.core.db.get_session", ctx)

    messages = [{"role": "system", "content": "Base system prompt."}]
    block = refresh_channel_context(messages, current_channel="telegram", chat_id=100)
    assert "Current medium: Telegram." in block
    assert "Recent Telegram thread (PRIMARY):" in block
    assert "Redesign my backyard gym" in block
    assert "Fix the roof beams on the Wendy house" in block
    # Cross-channel awareness is preserved and explicitly labeled
    assert "Recent cross-channel context (SECONDARY):" in block
    assert "[Remote App] User: Check my calendar from the phone" in block
    assert "[Desktop] User: Desktop voice chatter turn 39" in block

    # Switching to Desktop replaces the block cleanly without duplicating it
    block2 = refresh_channel_context(messages, current_channel="desktop", chat_id=100)
    assert "Current medium: Desktop." in block2
    assert "Recent Desktop thread (PRIMARY):" in block2
    assert "[Telegram] User: Fix the roof beams on the Wendy house" in block2
    assert messages[0]["content"].count(MARKER) == 1
    assert messages[0]["content"].count(END_MARKER) == 1
    db.close()
