"""Phase 1 tests: adaptive Tensology heartbeat cadence, instant wake, and frontend visibility guards."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from unittest.mock import patch

from distr.gui.web import server as web_server


def test_tensology_heartbeat_default_is_not_1s_polling_storm():
    assert web_server.TENSOLOGY_HEARTBEAT_SECONDS >= 15
    assert web_server.TENSOLOGY_WS_RECONCILE_SECONDS >= 30


def test_trigger_tensology_sync_wakes_loop_immediately():
    state_sync_calls: list[float] = []

    async def _run():
        with (
            patch("distr.core.tensology_client.send_tensology_heartbeat"),
            patch("distr.core.tensology_client.process_tensology_discussion_assessments"),
            patch("distr.core.tensology_client.process_tensology_discussion_context"),
            patch("distr.core.tensology_client.sync_tensology_execution_states", side_effect=lambda: state_sync_calls.append(time.monotonic())),
            patch("distr.core.tensology_project_removals.process_project_removals"),
            patch("distr.core.tensology_project_sync.sync_projects"),
        ):
            task = asyncio.create_task(web_server._tensology_heartbeat_loop(interval_seconds=60))
            try:
                # Wait for initial catch-up iteration
                for _ in range(50):
                    if len(state_sync_calls) >= 1:
                        break
                    await asyncio.sleep(0.01)
                assert len(state_sync_calls) == 1

                # Trigger immediate wake despite 60s interval
                t0 = time.monotonic()
                assert web_server.trigger_tensology_sync("unit_test") is True
                for _ in range(50):
                    if len(state_sync_calls) >= 2:
                        break
                    await asyncio.sleep(0.01)
                elapsed = time.monotonic() - t0
                assert len(state_sync_calls) >= 2
                assert elapsed < 1.0
            finally:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    asyncio.run(_run())


def test_ws_connected_skips_redundant_reconcile_between_cadence_ticks():
    reconcile_calls = 0
    state_calls = 0

    def _inc_reconcile():
        nonlocal reconcile_calls
        reconcile_calls += 1

    def _inc_state():
        nonlocal state_calls
        state_calls += 1

    sleep_count = 0

    async def _fast_sleep(_sec):
        nonlocal sleep_count
        sleep_count += 1
        if sleep_count >= 2:
            raise asyncio.CancelledError()
        return None

    with (
        patch("distr.core.tensology_stream.STREAM_STATE", {"connected": True}),
        patch("distr.core.tensology_client.send_tensology_heartbeat"),
        patch("distr.core.tensology_client.process_tensology_discussion_assessments"),
        patch("distr.core.tensology_client.process_tensology_discussion_context"),
        patch("distr.core.tensology_client.sync_tensology_execution_states", side_effect=_inc_state),
        patch("distr.core.tensology_project_removals.process_project_removals"),
        patch("distr.core.tensology_project_sync.sync_projects", side_effect=_inc_reconcile),
        patch("asyncio.sleep", side_effect=_fast_sleep),
    ):
        try:
            asyncio.run(web_server._tensology_heartbeat_loop(interval_seconds=15))
        except asyncio.CancelledError:
            pass

    # 2 loop iterations ran, but project sync only ran once because WS is connected (< 30s).
    assert state_calls == 2
    assert reconcile_calls == 1


def test_frontend_timers_guard_on_document_hidden():
    app_js = Path("distr/gui/web/static/development/app.js").read_text(encoding="utf-8")
    period_js = Path("distr/gui/web/static/development/reports/period.js").read_text(encoding="utf-8")
    auto_js = Path("distr/gui/web/static/development/automations/index.js").read_text(encoding="utf-8")

    assert "if (document.hidden) return;" in app_js
    assert "if (!document.hidden) updateElapsedTime();" in app_js
    assert "if (!document.hidden) scheduleLiveRefresh();" in period_js
    assert "if (!document.hidden && state.view === 'calendar'" in auto_js
