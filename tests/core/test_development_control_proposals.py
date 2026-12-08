"""Tests for full Incoming proposal lifecycle and routing in development_control."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

from distr.core.agent.tool_intents import forced_tool_names_for_text, is_workflow_follow_up
from distr.core.agent.tool_relevance import intent_tool_names
from distr.core.agent.tools.integrations.development_control import DevelopmentControlTool


SAMPLE_STOREFRONT = {
    "id": "tensology:182",
    "tensology_request_id": 182,
    "project_name": "Storefront",
    "title": "Resolve and resend four additional bounced Storefront birthday vouchers",
    "summary": "Mailgun logged four birthday vouchers that failed to deliver.",
    "source": "mailshot",
}

SAMPLE_OTHER = {
    "id": "tensology:190",
    "tensology_request_id": 190,
    "project_name": "BidDemo",
    "title": "Fix invoice PDF footer spacing",
    "summary": "Footer overlaps page number on mobile PDF export.",
    "source": "gmail",
}


def test_harvest_proposals_triggers_forced_triage_and_fresh_listing(monkeypatch):
    triage_calls = []
    list_calls = []
    monkeypatch.setattr(
        "distr.core.incoming.proposals.request_forced_triage",
        lambda: triage_calls.append(True),
    )
    monkeypatch.setattr(
        "distr.core.incoming.proposals.list_incoming_proposals",
        lambda **kwargs: list_calls.append(kwargs) or {"proposals": [SAMPLE_STOREFRONT], "counts": {"mailshot": 1}},
    )

    out = json.loads(DevelopmentControlTool()._run(action="harvest_proposals", limit=25))

    assert out["action"] == "harvested"
    assert len(triage_calls) == 1
    assert list_calls == [{"limit": 25, "refresh_local": True, "force": True}]
    assert len(out["proposals"]) == 1


def test_dismiss_proposal_resolves_by_numeric_id_query_or_single_active(monkeypatch):
    dismissed_rows = []
    monkeypatch.setattr(
        "distr.core.incoming.proposals.list_incoming_proposals",
        lambda **kwargs: {"proposals": [SAMPLE_STOREFRONT]},
    )
    monkeypatch.setattr(
        "distr.core.incoming.proposals.dismiss_proposal",
        lambda row: dismissed_rows.append(row["id"]) or True,
    )

    tool = DevelopmentControlTool()
    for kwargs in (
        {"proposal_id": "tensology:182"},
        {"proposal_id": "request 182"},
        {"query": "Storefront"},
        {"proposal_id": "it"},
        {},
    ):
        res = json.loads(tool._run(action="dismiss_proposal", **kwargs))
        assert res["action"] == "dismissed"
        assert res["proposal_id"] == "tensology:182"
        assert res["dismissed"] is True

    assert len(dismissed_rows) == 5


def test_dismiss_proposal_returns_candidates_when_ambiguous(monkeypatch):
    monkeypatch.setattr(
        "distr.core.incoming.proposals.list_incoming_proposals",
        lambda **kwargs: {"proposals": [SAMPLE_STOREFRONT, SAMPLE_OTHER]},
    )
    res = json.loads(DevelopmentControlTool()._run(action="dismiss_proposal", proposal_id="it"))
    assert "Multiple active proposals" in res["error"]
    assert {c["id"] for c in res["candidates"]} == {"tensology:182", "tensology:190"}


def test_queue_and_run_proposal_aliases_set_start_work(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "distr.core.incoming.proposals.list_incoming_proposals",
        lambda **kwargs: {"proposals": [SAMPLE_STOREFRONT]},
    )
    monkeypatch.setattr(
        "distr.core.incoming.proposals.create_proposal_thread",
        lambda row, start_work=False: calls.append((row["id"], start_work)) or {"thread_id": 401, "started": start_work},
    )

    tool = DevelopmentControlTool()
    queued = json.loads(tool._run(action="queue_proposal", query="Storefront"))
    started = json.loads(tool._run(action="run_proposal", proposal_id="182"))

    assert queued["action"] == "accepted"
    assert started["action"] == "started"
    assert calls == [("tensology:182", False), ("tensology:182", True)]


def test_list_dismissed_and_restore_and_run_storefront_proposal(monkeypatch):
    dismissed_history = [
        {
            "key": "tensology:182",
            "title": "Resolve and resend four additional bounced Storefront birthday vouchers",
            "summary": "Four bounced vouchers",
            "source": "mailshot",
            "created_at": "2026-12-06T12:00:00Z",
        },
        {
            "key": "tensology:190",
            "title": "Fix invoice PDF footer spacing",
            "summary": "BidDemo PDF",
            "source": "gmail",
            "created_at": "2026-12-05T12:00:00Z",
        },
    ]
    undismiss_calls = []
    thread_calls = []

    monkeypatch.setattr(
        "distr.core.incoming.proposals.list_dismissed_proposals",
        lambda limit=20: dismissed_history[:limit],
    )
    monkeypatch.setattr(
        "distr.core.incoming.proposals.undismiss_proposal",
        lambda key: undismiss_calls.append(key) or {"restored": True, "key": key, "proposal": SAMPLE_STOREFRONT},
    )
    monkeypatch.setattr(
        "distr.core.incoming.proposals.create_proposal_thread",
        lambda row, start_work=False: thread_calls.append((row["id"], start_work)) or {"thread_id": 512, "started": start_work},
    )

    tool = DevelopmentControlTool()
    listed = json.loads(tool._run(action="list_dismissed_proposals", query="Storefront"))
    assert listed["count"] == 1
    assert listed["dismissed_proposals"][0]["key"] == "tensology:182"

    restored_and_run = json.loads(
        tool._run(action="restore_proposal", query="Storefront", start_work=True)
    )
    assert restored_and_run["action"] == "restored_and_started"
    assert restored_and_run["restored"] is True
    assert restored_and_run["thread_handoff"]["thread_id"] == 512
    assert undismiss_calls == ["tensology:182"]
    assert thread_calls == [("tensology:182", True)]


def test_proposal_routing_and_anaphoric_dismiss_follow_up():
    for prompt in (
        "What's in my incoming proposals?",
        "Go and harvest",
        "Check incoming proposals and read them out",
        "That one Storefront proposal that I dismissed, can you actually restore it and go and run it?",
        "Dismiss the Storefront proposal",
    ):
        assert "development_control" in forced_tool_names_for_text(prompt), prompt
        assert "development_control" in intent_tool_names(prompt), prompt

    # Reproduces Chat 3991 -> 3992 -> 3993 from remote app
    assert is_workflow_follow_up("Can you dismiss it?")
    assert is_workflow_follow_up("Dismiss it")
    assert is_workflow_follow_up("Queue it as a ticket")
    assert is_workflow_follow_up("Restore it and run it")
    assert "development_control" in intent_tool_names("Can you dismiss it?")
    assert "development_control" in intent_tool_names(
        "A Tensology proposal needs your decision: for Storefront, Resolve and resend four additional bounced Storefront birthday vouchers. Say run it, queue it as a ticket, or dismiss."
    )
