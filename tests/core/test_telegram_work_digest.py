"""Tests for humanized, deduplicated, 2-3 minute coalesced Telegram work digests."""

from __future__ import annotations

from distr.core.telegram_run_record import (
    DIGEST_COALESCE_SECONDS,
    TelegramWorkDigest,
    _telegram_summary,
)
from distr.core.tensology_notify import _human_thread_summary


def test_telegram_summary_strips_robotic_check_boilerplate():
    report = (
        "100% done. Checks were skipped: no checks were required for this request, and no checks ran. "
        "The database load succeeded and your local copies of both Player1Sport databases now match production."
    )
    out = _telegram_summary(report, "success", title="Load latest Player1Sport DB")
    assert "Checks were skipped" not in out
    assert "no checks were required" not in out.lower()
    assert "Nothing needs you." not in out
    assert "Player1Sport" in out
    assert "match production." in out


def test_human_thread_summary_never_truncates_mid_word():
    raw = (
        "100% done. Checks were skipped: no checks were required for this request, and no checks ran. "
        "I'm starting the scheduled database load, checking the latest dump first. "
        "The RelightSA database load succeeded and your local database now matches production."
    )
    out = _human_thread_summary(raw, status="completed")
    assert not out.endswith("...")
    assert "Checks were skipped" not in out
    assert "I'm starting" not in out
    assert "matches production." in out


def test_work_digest_coalesces_multiple_completed_jobs_into_one_message():
    sent: list[str] = []
    scheduled: list[tuple[float, object]] = []
    now = [1000.0]

    class FakeTimer:
        def __init__(self, cb):
            self.cb = cb
            self.cancelled = False

        def cancel(self):
            self.cancelled = True

    def fake_schedule(delay, cb):
        t = FakeTimer(cb)
        scheduled.append((delay, t))
        return t

    class FakeManager:
        def send_to_telegram(self, *, text: str, **_kwargs):
            sent.append(text)
            return True

    digest = TelegramWorkDigest(
        FakeManager(),
        coalesce_seconds=150.0,
        max_wait_seconds=180.0,
        clock=lambda: now[0],
        schedule=fake_schedule,
    )
    assert DIGEST_COALESCE_SECONDS == 150.0

    digest.enqueue(key="job:relight", text="RelightSA (Load latest DB): Local database now matches production.", kind="success")
    now[0] += 30.0
    digest.enqueue(key="job:p1s", text="Player1Sport (Load latest DB): Both local databases now match production.", kind="success")
    now[0] += 25.0
    # Duplicate key should not double-list
    digest.enqueue(key="job:relight", text="RelightSA (Load latest DB): Local database now matches production.", kind="success")
    now[0] += 15.0
    digest.enqueue(key="job:spoortrack", text="Spoortrack (Load latest DB): Finished cleanly.", kind="success")

    # Nothing sent yet during the coalesce window
    assert sent == []
    assert len(scheduled) == 4
    # Fire the last active timer
    active_timer = scheduled[-1][1]
    assert not active_timer.cancelled
    active_timer.cb()

    assert len(sent) == 1
    msg = sent[0]
    assert "Finished (3 jobs):" in msg
    assert "RelightSA (Load latest DB)" in msg
    assert "Player1Sport (Load latest DB)" in msg
    assert "Spoortrack (Load latest DB)" in msg
    assert "Thread #" not in msg
    assert "actions ·" not in msg
    assert "Everything finished cleanly; nothing needs your attention." in msg


def test_work_digest_flushes_immediately_on_blocked_item_with_buffered_context():
    sent: list[str] = []

    class FakeTimer:
        def cancel(self):
            pass

    class FakeManager:
        def send_to_telegram(self, *, text: str, **_kwargs):
            sent.append(text)
            return True

    digest = TelegramWorkDigest(
        FakeManager(),
        coalesce_seconds=150.0,
        clock=lambda: 100.0,
        schedule=lambda _d, _cb: FakeTimer(),
    )
    digest.enqueue(key="job:merrypak", text="Merrypak (Load latest DB): Finished cleanly.", kind="success")
    assert sent == []

    digest.enqueue(
        key="job:relight-quote",
        text="RelightSA (Quote health check): Browser verification has not passed yet.",
        kind="input",
    )
    assert len(sent) == 1
    msg = sent[0]
    assert "Needs your attention:" in msg
    assert "RelightSA (Quote health check)" in msg
    assert "Finished (1 job):" in msg
    assert "Merrypak (Load latest DB)" in msg
