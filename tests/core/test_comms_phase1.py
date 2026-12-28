"""Phase 1 tests for distr.core.comms (CommsGateway + zero-leak voice guard)."""

from __future__ import annotations

from distr.core.comms import (
    CommsEvent,
    CommsGateway,
    bound_complete_sentences,
    find_robotic_leaks,
    format_client_message,
    format_owner_message,
    get_comms_gateway,
    sanitize_owner_text,
)
from distr.core.telegram_run_record import TelegramWorkDigest


class _FakeTimer:
    def __init__(self, cb):
        self.cb = cb
        self.cancelled = False

    def cancel(self):
        self.cancelled = True


class _FakeManager:
    def __init__(self):
        self.sent: list[dict] = []
        self.scheduled: list[tuple[float, _FakeTimer]] = []
        self._telegram_work_digest = TelegramWorkDigest(
            self,
            coalesce_seconds=150.0,
            max_wait_seconds=180.0,
            clock=lambda: 1000.0,
            schedule=self._schedule,
        )

    def _schedule(self, delay, cb):
        timer = _FakeTimer(cb)
        self.scheduled.append((delay, timer))
        return timer

    def send_to_telegram(self, *, text: str, reply_markup=None, **kwargs):
        self.sent.append({"text": text, "reply_markup": reply_markup, **kwargs})
        return True


def test_find_robotic_leaks_detects_all_forbidden_tokens():
    noisy = (
        "Thread #412 candidate_id=99 Run INCOMPLETE (missing proof). "
        "Checks were skipped: no checks were required for this request. "
        "1 actions · 1 verified. Project execution session completed. "
        "Workflow completed successfully. [UNPROVEN] Ticket #88. "
        "Classified as ops. Folded adds: 2 items. Also an em\u2014dash and en\u2013dash."
    )
    leaks = find_robotic_leaks(noisy)
    joined = " | ".join(leaks)
    assert "Thread #412" in joined
    assert "candidate_id=99" in joined
    assert "Run INCOMPLETE" in joined
    assert "Checks were skipped" in joined
    assert "no checks were required" in joined
    assert "actions ·" in joined
    assert "Project execution session" in joined
    assert "Workflow completed successfully" in joined
    assert "[UNPROVEN] Ticket #" in joined
    assert "Classified as" in joined
    assert "Folded adds:" in joined
    assert "\u2014" in leaks
    assert "\u2013" in leaks

    assert find_robotic_leaks("RelightSA: The local database now matches production.") == []


def test_bound_complete_sentences_never_chops_mid_word_or_uses_ellipsis():
    text = (
        "The RelightSA database restore finished cleanly. "
        "All tables match the latest production dump. "
        "No follow-up action is needed on your side today."
    )
    bounded = bound_complete_sentences(text, max_chars=98)
    assert bounded == (
        "The RelightSA database restore finished cleanly. "
        "All tables match the latest production dump."
    )
    assert not bounded.endswith("...")

    # Single over-length sentence must trim at word boundary + period, never mid-word.
    long_sentence = (
        "The scheduled overnight database synchronization completed across every tenant schema "
        "without encountering any locking conflicts or unexpected schema drift"
    )
    trimmed = bound_complete_sentences(long_sentence, max_chars=70)
    assert len(trimmed) <= 70
    assert trimmed.endswith(".")
    assert not trimmed.endswith("...")
    # Every word before the final period must be a complete word from the original text.
    original_words = set(long_sentence.split())
    for word in trimmed[:-1].split():
        assert word in original_words


def test_sanitize_owner_text_strips_boilerplate_and_leaves_zero_leaks():
    raw = (
        "100% done. [HIGH] Thread #501 (candidate_id=42): "
        "Checks were skipped: no checks were required for this request, and no checks ran. "
        "I'm starting the scheduled database load, checking the latest dump first. "
        "1 actions · 1 verified. Project execution session completed. "
        "Workflow completed successfully. Run INCOMPLETE (stale guard). "
        "RelightSA\u2014local database now matches production (2025\u20132026)."
    )
    clean = sanitize_owner_text(raw)
    assert find_robotic_leaks(clean) == []
    assert "100% done" not in clean
    assert "[HIGH]" not in clean
    assert "I'm starting" not in clean
    assert "RelightSA" in clean
    assert "local database now matches production" in clean
    assert "2025-2026" in clean


def test_format_owner_message_renders_calm_chief_of_staff_prose():
    success_event = CommsEvent(
        audience="owner",
        channel="telegram",
        urgency="coalesce",
        kind="success",
        project="Player1Sport",
        job_name="Load latest DB",
        outcome="100% done. Checks were skipped: no checks were required. Both local databases now match production.",
    )
    msg = format_owner_message(success_event)
    assert msg == "Player1Sport (Load latest DB): Both local databases now match production."
    assert find_robotic_leaks(msg) == []

    failure_event = CommsEvent(
        audience="owner",
        channel="telegram",
        urgency="interrupt",
        kind="failure",
        project="RelightSA",
        job_name="Quote health check",
        blocker="Run INCOMPLETE (Thread #99): The staging site returned a 502 error\u2014Nginx could not reach Django.",
        next_action="Restart the app service before rerunning the check.",
    )
    fail_msg = format_owner_message(failure_event)
    assert fail_msg.startswith("RelightSA (Quote health check):")
    assert "502 error" in fail_msg
    assert "Restart the app service" in fail_msg
    assert find_robotic_leaks(fail_msg) == []

    approval_event = CommsEvent(
        audience="owner",
        channel="telegram",
        urgency="interrupt",
        kind="approval",
        project="Merrypak",
        job_name="Deploy checkout fix",
        blocker="Ready to push the checkout fix to production.",
        next_action="Tap Approve to deploy now.",
    )
    apr_msg = format_owner_message(approval_event)
    assert apr_msg == (
        "Merrypak (Deploy checkout fix): Ready to push the checkout fix to production. "
        "Tap Approve to deploy now."
    )
    assert find_robotic_leaks(apr_msg) == []


def test_format_client_message_enforces_single_dev_voice_and_strips_jargon():
    raw = (
        "Quick update: we've fixed the checkout timeout\u2014our team updated the payment handler "
        "in distr/core/checkout.py:42 (commit a1b2c3d4) (42 tests passed). "
        "In plain English: we deployed the fix to Ticket #314 (Thread #91) and we checked it live. "
        "Let us know if you see any issues on your side (2025\u20132026)."
    )
    out = format_client_message(raw, contact="Mark", channel="whatsapp")
    assert "Quick update" not in out
    assert "In plain English" not in out
    assert "we've" not in out.lower()
    assert "our team" not in out.lower()
    assert "let us" not in out.lower()
    assert "distr/core/checkout.py" not in out
    assert "a1b2c3d4" not in out
    assert "42 tests passed" not in out
    assert "Ticket #314" not in out
    assert "Thread #91" not in out
    assert "\u2014" not in out
    assert "\u2013" not in out
    assert "I've fixed the checkout timeout" in out
    assert "I updated the payment handler" in out
    assert "I deployed the fix" in out
    assert "I checked it live" in out
    assert "Let me know" in out
    assert find_robotic_leaks(out) == []


def test_gateway_coalesce_routes_through_telegram_work_digest():
    gw = CommsGateway()
    mgr = _FakeManager()

    ev1 = CommsEvent(
        audience="owner",
        channel="telegram",
        urgency="coalesce",
        kind="success",
        project="RelightSA",
        job_name="Load latest DB",
        outcome="Local database now matches production.",
        dedupe_key="job:relight",
    )
    ev2 = CommsEvent(
        audience="owner",
        channel="telegram",
        urgency="coalesce",
        kind="success",
        project="Spoortrack",
        job_name="Load latest DB",
        outcome="Finished cleanly.",
        dedupe_key="job:spoortrack",
    )

    r1 = gw.dispatch(ev1, manager=mgr)
    r2 = gw.dispatch(ev2, manager=mgr)

    assert r1["ok"] is True
    assert r1["route"] == "telegram_coalesce"
    assert r1["leaks"] == []
    assert r2["ok"] is True
    assert r2["route"] == "telegram_coalesce"
    # Still buffered in the 2.5-min coalesce window.
    assert mgr.sent == []

    # Trigger the active coalesce timer.
    mgr.scheduled[-1][1].cb()
    assert len(mgr.sent) == 1
    body = mgr.sent[0]["text"]
    assert "Finished (2 jobs):" in body
    assert "RelightSA (Load latest DB)" in body
    assert "Spoortrack (Load latest DB)" in body


def test_gateway_interrupt_with_buttons_sends_immediately_with_inline_keyboard():
    gw = CommsGateway()
    mgr = _FakeManager()

    ev = CommsEvent(
        audience="owner",
        channel="telegram",
        urgency="interrupt",
        kind="approval",
        project="Merrypak",
        job_name="Deploy fix",
        blocker="Ready to deploy the order confirmation fix.",
        buttons=[
            {"label": "Approve", "callback_data": "apr:yes:42"},
            {"label": "Deny", "callback_data": "apr:no:42"},
        ],
    )
    res = gw.dispatch(ev, manager=mgr)
    assert res["ok"] is True
    assert res["route"] == "telegram_interrupt_buttons"
    assert res["leaks"] == []
    assert len(mgr.sent) == 1
    assert mgr.sent[0]["text"] == res["rendered"]
    assert mgr.sent[0]["reply_markup"] == {
        "inline_keyboard": [
            [
                {"text": "Approve", "callback_data": "apr:yes:42"},
                {"text": "Deny", "callback_data": "apr:no:42"},
            ]
        ]
    }


def test_gateway_interrupt_without_buttons_flushes_buffered_completions_together():
    gw = CommsGateway()
    mgr = _FakeManager()

    buffered = CommsEvent(
        audience="owner",
        channel="telegram",
        urgency="coalesce",
        kind="success",
        project="Merrypak",
        job_name="Load latest DB",
        outcome="Finished cleanly.",
        dedupe_key="job:merrypak",
    )
    gw.dispatch(buffered, manager=mgr)
    assert mgr.sent == []

    urgent = CommsEvent(
        audience="owner",
        channel="telegram",
        urgency="interrupt",
        kind="input",
        project="RelightSA",
        job_name="Quote health check",
        blocker="Browser verification has not passed yet.",
        dedupe_key="job:relight-quote",
    )
    res = gw.dispatch(urgent, manager=mgr)
    assert res["ok"] is True
    assert res["route"] == "telegram_interrupt_flush"
    assert res["leaks"] == []
    assert len(mgr.sent) == 1
    msg = mgr.sent[0]["text"]
    assert "Needs your attention:" in msg
    assert "RelightSA (Quote health check)" in msg
    assert "Finished (1 job):" in msg
    assert "Merrypak (Load latest DB)" in msg


def test_gateway_digest_queue_and_missing_manager_graceful_fallback():
    gw = CommsGateway(max_digest_items=2)

    for idx in range(3):
        res = gw.dispatch(
            CommsEvent(
                audience="owner",
                channel="telegram",
                urgency="digest",
                kind="info",
                project=f"Proj{idx}",
                outcome=f"Routine sync {idx} finished.",
                dedupe_key=f"sync:{idx}",
            )
        )
        assert res["ok"] is True
        assert res["route"] == "digest_queue"
        assert res["leaks"] == []

    # Bounded queue keeps the latest 2 items.
    pending = gw.get_pending_digest_items()
    assert len(pending) == 2
    assert pending[0]["project"] == "Proj1"
    assert pending[1]["project"] == "Proj2"

    consumed = gw.consume_digest_items()
    assert len(consumed) == 2
    assert gw.get_pending_digest_items() == []

    # Missing manager never raises and reports graceful failure.
    missing = gw.dispatch(
        CommsEvent(
            audience="owner",
            channel="telegram",
            urgency="coalesce",
            kind="success",
            project="RelightSA",
            outcome="All good.",
        ),
        manager=None,
    )
    assert missing["ok"] is False
    assert missing["reason"] == "missing_manager"
    assert missing["leaks"] == []

    # Singleton accessor returns the same instance.
    assert get_comms_gateway() is get_comms_gateway()
