"""Phase 4 tests: chief-of-staff digest grouping, optional LLM rewriter fallback,
and Development thread executive summary."""

from __future__ import annotations

from distr.core.comms import (
    build_thread_executive_summary,
    find_robotic_leaks,
    group_completed_digest_items,
    polish_digest_message,
)
from distr.core.telegram_run_record import TelegramWorkDigest


def test_group_completed_digest_items_collapses_four_sibling_db_loads():
    items = [
        {"text": "RelightSA (Load latest DB): Finished cleanly.", "kind": "success"},
        {"text": "Player1Sport (Load latest DB): Finished cleanly.", "kind": "success"},
        {"text": "Spoortrack (Load latest DB): Finished cleanly.", "kind": "success"},
        {"text": "Merrypak (Load latest DB): Finished cleanly.", "kind": "success"},
    ]
    grouped = group_completed_digest_items(items)
    assert grouped == [
        "All 4 database loads finished cleanly (RelightSA, Player1Sport, Spoortrack, Merrypak)."
    ]
    assert find_robotic_leaks(grouped[0]) == []


def test_group_completed_digest_items_preserves_unique_outcomes_and_mixed_jobs():
    items = [
        {"text": "Load latest RelightSA DB: Finished cleanly.", "kind": "success"},
        {"text": "Load latest Player1Sport DB: Finished cleanly.", "kind": "success"},
        {"text": "Load latest Spoortrack DB: Finished cleanly.", "kind": "success"},
        {"text": "Load latest Merrypak DB: Finished cleanly.", "kind": "success"},
        {"text": "AuctionNow (Quote fix): Tax rounding updated and verified.", "kind": "success"},
    ]
    grouped = group_completed_digest_items(items)
    assert len(grouped) == 2
    assert grouped[0] == "All 4 database loads finished cleanly (RelightSA, Player1Sport, Spoortrack, Merrypak)."
    assert grouped[1] == "AuctionNow (Quote fix): Tax rounding updated and verified."


def test_telegram_work_digest_uses_grouping_and_preserves_blocked_items():
    class FakeManager:
        def send_to_telegram(self, *, text: str, **_kwargs):
            return True

    digest = TelegramWorkDigest(FakeManager())
    items = [
        {"dedupe": "1", "text": "RelightSA (Load latest DB): Finished cleanly.", "kind": "success", "project": "RelightSA", "title": ""},
        {"dedupe": "2", "text": "Player1Sport (Load latest DB): Finished cleanly.", "kind": "success", "project": "Player1Sport", "title": ""},
        {"dedupe": "3", "text": "Spoortrack (Load latest DB): Finished cleanly.", "kind": "success", "project": "Spoortrack", "title": ""},
        {"dedupe": "4", "text": "Merrypak (Load latest DB): Finished cleanly.", "kind": "success", "project": "Merrypak", "title": ""},
        {"dedupe": "5", "text": "RelightSA (Quote health check): Browser verification has not passed yet.", "kind": "input", "project": "RelightSA", "title": ""},
    ]
    msg = digest.format_digest(items)
    assert "Needs your attention:" in msg
    assert "RelightSA (Quote health check): Browser verification has not passed yet." in msg
    assert "All 4 database loads finished cleanly (RelightSA, Player1Sport, Spoortrack, Merrypak)." in msg
    assert find_robotic_leaks(msg) == []


def test_polish_digest_message_accepts_clean_rewriter():
    fallback = "All 4 database loads finished cleanly (RelightSA, Player1Sport, Spoortrack, Merrypak)."
    items = [{"text": "RelightSA (Load latest DB): Finished cleanly.", "kind": "success"}]

    def clean_rewriter(_items, _fallback):
        return "Morning update: all four database syncs completed cleanly with nothing waiting on you."

    out = polish_digest_message(items, deterministic_fallback=fallback, llm_rewriter=clean_rewriter)
    assert out == "Morning update: all four database syncs completed cleanly with nothing waiting on you."
    assert find_robotic_leaks(out) == []


def test_polish_digest_message_falls_back_on_error_empty_or_leaks():
    fallback = "All 4 database loads finished cleanly (RelightSA, Player1Sport, Spoortrack, Merrypak)."
    items = [{"text": "RelightSA (Load latest DB): Finished cleanly.", "kind": "success"}]

    def raising_rewriter(_items, _fallback):
        raise RuntimeError("LLM timeout")

    def empty_rewriter(_items, _fallback):
        return "   "

    def thread_leak_rewriter(_items, _fallback):
        return "Thread #482 finished all database loads cleanly."

    def checks_leak_rewriter(_items, _fallback):
        return "Checks were skipped: no checks were required. All database loads finished."

    def emdash_leak_rewriter(_items, _fallback):
        return "All 4 database loads finished \u2014 nothing needs your attention."

    for bad in (
        raising_rewriter,
        empty_rewriter,
        thread_leak_rewriter,
        checks_leak_rewriter,
        emdash_leak_rewriter,
    ):
        assert polish_digest_message(items, deterministic_fallback=fallback, llm_rewriter=bad) == fallback


def test_thread_executive_summary_hides_card_for_short_one_liner():
    summary = build_thread_executive_summary(
        "Enabled the cache flag in settings.",
        status="completed",
    )
    assert summary["outcome"] == "Enabled the cache flag in settings."
    assert summary["proof"] == ""
    assert summary["your_call"] == ""
    assert summary["show_card"] is False
    assert find_robotic_leaks(summary["outcome"]) == []


def test_thread_executive_summary_strips_boilerplate_and_shows_verified_long_turn():
    raw = (
        "100% done. Checks were skipped: no checks were required for this request, and no checks ran. "
        "Project execution session completed. "
        "I updated the checkout rounding helper so VAT totals match the invoice PDF across all South African currencies. "
        "Edge cases with zero-rated items and partial discounts now stay consistent end to end.\n\n"
        "```python\n"
        "def round_zar(amount):\n"
        "    return round(amount, 2)\n"
        "```"
    )
    summary = build_thread_executive_summary(
        raw,
        status="completed",
        verification={"status": "passed", "passed": True},
    )
    assert summary["show_card"] is True
    assert summary["proof"] == "Verified cleanly"
    assert summary["your_call"] == ""
    assert "100% done" not in summary["outcome"].lower()
    assert "Checks were skipped" not in summary["outcome"]
    assert "Project execution session" not in summary["outcome"]
    assert "VAT totals" in summary["outcome"]
    assert "\u2014" not in summary["outcome"] and "\u2013" not in summary["outcome"]
    assert find_robotic_leaks(summary["outcome"]) == []


def test_thread_executive_summary_blocked_on_browser_verification():
    raw = (
        "Updated the quote form layout and saved the CSS fixes. "
        "Please run or confirm the browser verification check on the quote page before we mark this done."
    )
    summary = build_thread_executive_summary(
        raw,
        status="blocked",
        verification={"status": "pending", "missing": ["browser_verification"]},
        needs_input=True,
    )
    assert summary["show_card"] is True
    assert summary["proof"] == "Waiting on browser check"
    assert "browser verification" in summary["your_call"].lower()
    assert find_robotic_leaks(summary["outcome"]) == []
    assert find_robotic_leaks(summary["proof"]) == []
    assert find_robotic_leaks(summary["your_call"]) == []


def test_thread_executive_summary_failed_turn_and_no_checks_boilerplate():
    summary = build_thread_executive_summary(
        "The migration stopped because the staging database refused the connection \u2014 port 5432 was unreachable.",
        status="failed",
        verification={"status": "skipped", "required": False, "ran": 0},
    )
    assert summary["show_card"] is True
    assert summary["proof"] == ""
    assert summary["your_call"] != ""
    assert "\u2014" not in summary["outcome"]
    assert "no checks were required" not in summary["proof"].lower()
    assert find_robotic_leaks(summary["outcome"]) == []
    assert find_robotic_leaks(summary["your_call"]) == []
