"""Phase 2 tests: humanized intake prompts, Jira digests, and initiative nudges."""

from __future__ import annotations

import json
from types import SimpleNamespace

from distr.core.comms import find_robotic_leaks
from distr.core.initiative.planners import format_pending_proposals_markdown
from distr.core.initiative.service.execution_nudges import InitiativeNudgeMixin
from distr.core.kanban.jira_intake import format_jira_intake_digest
from distr.core.kanban.whatsapp_intake_approval import format_approval_prompt, intake_markup
from distr.core.kanban.whatsapp_intake_rules import (
    IntakeSurfaceDecision,
    format_announce_speech,
    format_telegram_notice,
)


def _assert_clean(text: str) -> None:
    assert text.strip(), "expected non-empty humanized text"
    assert find_robotic_leaks(text) == [], f"robotic leaks found: {find_robotic_leaks(text)}"
    assert "\u2014" not in text
    assert "\u2013" not in text
    assert "..." not in text


def test_format_approval_prompt_is_natural_and_leak_free():
    prompt = format_approval_prompt(
        draft_text="Client: Checkout fails on Safari\u2014please check Thread #42 (candidate_id=9).",
        classified_action="run_workflow",
        classified_reason="Project-linked WhatsApp batch for Storefront\u2013Prod",
        added_instructions=["Include iOS 18 repro steps (2025\u20132026)"],
    )
    _assert_clean(prompt)
    assert "Linked inbound work ready for your call" not in prompt
    assert "Classified as" not in prompt
    assert "Folded adds:" not in prompt
    assert "snapshot the incoming WhatsApp messages" not in prompt
    assert "Extra notes:" in prompt
    assert "Include iOS 18 repro steps" in prompt
    assert "**Yes**" in prompt and "**Add**" in prompt and "**No**" in prompt

    # Callback payloads and button structure remain intact.
    markup = intake_markup("tok123")
    buttons = markup["inline_keyboard"][0]
    assert [(b["text"], b["callback_data"]) for b in buttons] == [
        ("Yes", "wi:tok123:yes"),
        ("No", "wi:tok123:no"),
        ("Add", "wi:tok123:add"),
    ]


def test_format_telegram_notice_and_announce_speech_are_clean():
    decision = IntakeSurfaceDecision(
        surface_mode="board_linked",
        linked=True,
        board_id=7,
        board_name="Storefront\u2014Ops",
        contact_name="Mark",
    )
    long_preview = (
        "Thread #99 candidate_id=14: The payment page timed out during checkout\u2014customers "
        "saw a blank spinner after clicking pay. Please check the gateway logs and confirm "
        "whether the webhook retries completed cleanly for orders placed between 08:00\u201309:00."
    )
    notice = format_telegram_notice(decision, preview=long_preview)
    _assert_clean(notice)
    assert "board-linked" not in notice.lower()
    assert "Mark" in notice
    assert "Storefront" in notice
    assert "Thread #99" not in notice
    assert "candidate_id=14" not in notice
    assert "\u2026" not in notice

    speech = format_announce_speech(decision, preview=long_preview)
    _assert_clean(speech)
    assert "Mark" in speech
    assert "\u2026" not in speech


def test_format_jira_intake_digest_is_scannable_and_leak_free():
    single = format_jira_intake_digest([
        {
            "id": 101,
            "external_id": "SHOP-12",
            "title": "SHOP-12: [HIGH] Fix checkout\u2014Safari timeout (Thread #41)",
        }
    ])
    _assert_clean(single)
    assert "1 new Jira ticket ready on your board:" in single
    assert "1. SHOP-12: Fix checkout, Safari timeout" in single
    assert "(#101)" not in single
    assert "[HIGH]" not in single

    long_title = (
        "SHOP-99: Investigate intermittent webhook retries across multiple payment gateways "
        "when the upstream settlement service responds slowly during peak checkout traffic windows"
    )
    multi = format_jira_intake_digest([
        {"id": 1, "external_id": "SHOP-99", "title": long_title},
        {"id": 2, "key": "SHOP-100", "title": "Update invoice PDF dates (2025\u20132026)"},
    ])
    _assert_clean(multi)
    assert "2 new Jira tickets ready on your board:" in multi
    assert "SHOP-99:" in multi
    assert "SHOP-100: Update invoice PDF dates (2025-2026)" in multi
    # Verify no mid-word truncation on the bounded long title.
    first_item = multi.splitlines()[1]
    assert not first_item.endswith("...")
    assert not first_item.endswith("\u2026")


def test_format_pending_proposals_markdown_removes_leaks_and_bounds_cleanly():
    long_rationale = (
        "Checks were skipped: no checks were required. "
        "The background queue stopped processing scheduled invoices after the overnight deploy. "
        "Restarting the worker and verifying the next billing cycle will clear the backlog cleanly "
        "without dropping any pending customer notifications."
    )
    block = format_pending_proposals_markdown([
        {
            "id": 14,
            "project": {"name": "Storefront\u2014Live"},
            "title": "[HIGH] candidate_id=77 Restart invoice worker",
            "priority": "high",
            "rationale": long_rationale,
        },
        {
            "id": 15,
            "project": {"name": "BidDemo"},
            "title": "[MEDIUM] Add CSV export (2025\u20132026)",
            "priority": "medium",
            "rationale": "Project execution session completed. Export requested by ops.",
        },
    ])
    _assert_clean(block)
    assert "candidate_id=" not in block
    assert "[HIGH]" not in block
    assert "[MEDIUM]" not in block
    assert "Checks were skipped" not in block
    assert "Project execution session" not in block
    assert "#14 Restart invoice worker - Storefront, Live **(urgent)**" in block
    assert "#15 Add CSV export (2025-2026) - BidDemo" in block
    assert "**(urgent)**" not in block.splitlines()[3]


def test_clean_summary_fragment_and_execution_human_summary_strip_leaks(monkeypatch):
    long_noisy = (
        "Run INCOMPLETE (stale guard): Checks were skipped: no checks were required. "
        "Project execution session completed. "
        "The database migration finished cleanly across every tenant schema\u2014all production "
        "tables now match the expected layout and the backup verification passed without errors."
    )
    cleaned = InitiativeNudgeMixin._clean_summary_fragment(long_noisy, max_len=150)
    _assert_clean(cleaned)
    assert len(cleaned) <= 150
    assert "Run INCOMPLETE" not in cleaned
    assert "Checks were skipped" not in cleaned
    assert "Project execution session" not in cleaned
    assert "database migration finished cleanly" in cleaned

    class _FakeQuery:
        def __init__(self, run_obj):
            self._run = run_obj

        def filter(self, *args, **kwargs):
            return self

        def first(self):
            return self._run

    class _FakeSession:
        def __init__(self, run_obj):
            self._run = run_obj

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def query(self, *args, **kwargs):
            return _FakeQuery(self._run)

    fake_run = SimpleNamespace(
        id=55,
        run_data=json.dumps({
            "live_agent_context": {
                "latest_terminal_summary": (
                    "Project execution session completed. Checks were skipped: no checks were required. "
                    "Run INCOMPLETE: Checkout fix is live\u2014ready for review (Thread #12)."
                )
            }
        }),
    )
    monkeypatch.setattr("distr.core.db.get_session", lambda: _FakeSession(fake_run))

    mixin = InitiativeNudgeMixin()
    summary = mixin._execution_human_summary(SimpleNamespace(run_id=55))
    _assert_clean(summary)
    assert "Project execution session" not in summary
    assert "Checks were skipped" not in summary
    assert "Run INCOMPLETE" not in summary
    assert "Thread #12" not in summary
    assert "Checkout fix is live" in summary
