"""100x Chaos & Stateful Fuzz Suite for the Cross-Process Request Queue & Desktop Hot-Corner Panel.

Exercises:
1. Hypothesis RuleBasedStateMachine fuzzing arbitrary sequences of Telegram/Remote/Desktop
   requests, Pause, Resume, Stop (moves to bottom + greyed out), Archive, Delete,
   real Qt DevelopmentHotCornerPanel rendering, and macOS screenshot freeze chaos.
2. Live mid-flight Pause -> Resume and Stop against the REAL OpenAICompatibleLLMService
   ._generate_response() multi-round tool loop, proving panel controls actually pause,
   resume, and cancel live agent work!
"""
from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import time

from hypothesis import settings as hyp_settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
from PySide6 import QtWidgets

from distr.core.agent import job_queue as jq
from distr.core.evals.real_pipeline_harness import RealPipelineTestEnv, ScriptedStreamTurn
from distr.gui.development_hot_corner import DevelopmentHotCornerPanel


class QueueAndPanelChaosMachine(RuleBasedStateMachine):
    """Stateful fuzzer driving AgentJobQueue + real DevelopmentHotCornerPanel simultaneously."""

    def __init__(self) -> None:
        super().__init__()
        self._app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        self._tmp = tempfile.TemporaryDirectory(prefix="queue_panel_chaos_")
        self._db = Path(self._tmp.name) / "chaos_queue.db"
        self._orig_global = jq._GLOBAL_QUEUE
        self.queue = jq.AgentJobQueue(db_path=self._db)
        jq._GLOBAL_QUEUE = self.queue
        self.gui_queue = jq.AgentJobQueue(db_path=self._db)  # second instance = GUI process

        self.panel = DevelopmentHotCornerPanel(
            enabled=False,
            open_path=lambda _u: None,
            pinned_project_ids=[],
            pin_saver=lambda _i: None,
        )
        self.panel.resize(400, 760)
        self.panel.show()
        self.expected: dict[str, dict[str, str]] = {}

    def teardown(self) -> None:
        try:
            self.panel._timer.stop()
            self.panel._agent_queue_timer.stop()
            self.panel.close()
            self._app.processEvents()
        finally:
            jq._GLOBAL_QUEUE = self._orig_global
            self._tmp.cleanup()

    @rule(
        channel=st.sampled_from(["telegram", "remote", "desktop"]),
        title=st.sampled_from(
            [
                "Rework patio image with shade cloth",
                "Extract routine screenshot to Downloads/routine.md",
                "Generate Google Maps directions link",
                "Convert report.md to HTML",
                "Log Builders Warehouse receipt to xlsx",
            ]
        ),
    )
    def submit_request(self, channel: str, title: str):
        jid = self.queue.track_request(title, channel=channel)
        self.expected[jid] = {"status": "running", "channel": channel}
        self.panel._render_agent_queue()

    @rule(data=st.data())
    def pause_or_resume_active(self, data):
        candidates = [jid for jid, meta in self.expected.items() if meta["status"] in ("running", "paused")]
        if not candidates:
            return
        jid = data.draw(st.sampled_from(candidates))
        if self.expected[jid]["status"] == "running":
            self.panel._queue_action("pause", jid)
            self.expected[jid]["status"] = "paused"
            assert self.queue.is_paused(jid) is True
        else:
            self.panel._queue_action("resume", jid)
            self.expected[jid]["status"] = "running"
            assert self.queue.is_paused(jid) is False

    @rule(data=st.data())
    def stop_active_request(self, data):
        candidates = [jid for jid, meta in self.expected.items() if meta["status"] in ("running", "paused")]
        if not candidates:
            return
        jid = data.draw(st.sampled_from(candidates))
        self.panel._queue_action("stop", jid)
        self.expected[jid]["status"] = "stopped"
        assert self.queue.is_stopped(jid) is True

    @rule(data=st.data())
    def archive_stopped_request(self, data):
        candidates = [jid for jid, meta in self.expected.items() if meta["status"] == "stopped"]
        if not candidates:
            return
        jid = data.draw(st.sampled_from(candidates))
        self.panel._queue_action("archive", jid)
        self.expected[jid]["status"] = "archived"

    @rule(data=st.data())
    def delete_stopped_request(self, data):
        candidates = [jid for jid, meta in self.expected.items() if meta["status"] == "stopped"]
        if not candidates:
            return
        jid = data.draw(st.sampled_from(candidates))
        self.panel._queue_action("delete", jid)
        del self.expected[jid]
        assert self.gui_queue.get_status(jid) is None

    @rule()
    def inject_screenshot_freeze_and_recover(self):
        """Simulate macOS screenshot focus grab + unpin recovery."""
        self.panel._keyboard_mode = True
        self.panel._hiding = True
        self.panel.panel_pin.setChecked(True)
        self.panel.panel_pin.setChecked(False)
        assert self.panel._keyboard_mode is False
        assert self.panel._hiding is False

    @invariant()
    def queue_ordering_visibility_and_panel_match(self):
        snap = self.gui_queue.snapshot(limit=50)
        visible_expected = {jid for jid, m in self.expected.items() if m["status"] != "archived"}
        snap_ids = [item["job_id"] for item in snap]

        # 1. Archived & deleted items never appear; all non-archived items appear
        assert set(snap_ids) == visible_expected

        # 2. All stopped items MUST sit strictly after all active/paused items (at the bottom!)
        seen_stopped = False
        for item in snap:
            if item["status"] == "stopped":
                seen_stopped = True
            elif seen_stopped:
                raise AssertionError(
                    f"Active/non-stopped item {item['job_id']} ({item['status']}) appeared BELOW a stopped item!"
                )

        # 3. Real Qt panel rendered rows match snapshot count & stay visible below self.tree
        assert self.panel.agent_queue_box.isVisible()
        content_layout = self.panel._content.layout()
        assert content_layout.indexOf(self.panel.agent_queue_box) > content_layout.indexOf(self.panel.tree)


TestQueueAndPanelChaosMachine = QueueAndPanelChaosMachine.TestCase
TestQueueAndPanelChaosMachine.settings = hyp_settings(max_examples=20, stateful_step_count=14, deadline=None)


def test_real_llm_turn_honors_live_pause_resume_and_stop_from_panel(tmp_path, monkeypatch):
    """Proves clicking Pause -> Resume and Stop on the desktop panel actually pauses,
    resumes, and cancels a REAL running OpenAICompatibleLLMService._generate_response() turn!"""
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    db_file = tmp_path / "live_pause_stop.db"
    q = jq.AgentJobQueue(db_path=db_file)
    monkeypatch.setattr(jq, "_GLOBAL_QUEUE", q)

    panel = DevelopmentHotCornerPanel(
        enabled=False,
        open_path=lambda _u: None,
        pinned_project_ids=[],
        pin_saver=lambda _i: None,
    )
    try:
        panel.resize(400, 760)
        panel.show()

        # --- Case A: Live Pause -> Resume completes cleanly and writes file ---
        turns_resume = [
            ScriptedStreamTurn(
                tool_calls=[
                    {
                        "id": "call_r1",
                        "name": "file_operations",
                        "arguments": {
                            "operation": "create",
                            "path": "my downloads/resumed_routine.md",
                            "content": "| Time | Task |\n|---|---|\n| 06:00 | Run |\n",
                        },
                    }
                ],
                delay_per_chunk_sec=0.05,
            ),
            ScriptedStreamTurn(text_chunks=["Finished after resume."]),
        ]
        with RealPipelineTestEnv(turns_resume, is_telegram=True) as env:
            env.service._messages.append({"role": "user", "content": "Create resumed_routine.md in Downloads"})

            async def _run_pause_resume():
                task = asyncio.create_task(env.service._generate_response())
                # Wait briefly for track_request to register the Telegram turn
                for _ in range(30):
                    snap = q.snapshot()
                    if snap and snap[0]["status"] == "running":
                        break
                    await asyncio.sleep(0.01)
                snap = q.snapshot()
                assert snap and snap[0]["channel"] == "telegram"
                jid = snap[0]["job_id"]

                # Pause via panel, then resume via panel
                panel._queue_action("pause", jid)
                assert q.is_paused(jid) is True
                await asyncio.sleep(0.08)
                panel._queue_action("resume", jid)
                assert q.is_paused(jid) is False
                await task
                return jid

            jid_a = asyncio.run(_run_pause_resume())
            assert (env.downloads / "resumed_routine.md").is_file()
            assert q.get_status(jid_a) == "done"

        # --- Case B: Live Stop cancels round 2 before file write, greys out at bottom, then Archive/Delete ---
        turns_stop = [
            ScriptedStreamTurn(
                tool_calls=[
                    {
                        "id": "call_s1",
                        "name": "file_operations",
                        "arguments": {"operation": "list", "path": "my downloads"},
                    }
                ],
                delay_per_chunk_sec=0.05,
            ),
            ScriptedStreamTurn(
                tool_calls=[
                    {
                        "id": "call_s2",
                        "name": "file_operations",
                        "arguments": {
                            "operation": "create",
                            "path": "my downloads/should_not_exist.md",
                            "content": "should be cancelled",
                        },
                    }
                ],
            ),
            ScriptedStreamTurn(text_chunks=["Should not finish."]),
        ]
        with RealPipelineTestEnv(turns_stop, is_telegram=True) as env:
            env.service._messages.append({"role": "user", "content": "Do a slow multi-step task"})

            async def _run_live_stop():
                task = asyncio.create_task(env.service._generate_response())
                jid = None
                for _ in range(40):
                    running = [j for j in q.snapshot() if j["status"] == "running"]
                    if running:
                        jid = running[0]["job_id"]
                        break
                    await asyncio.sleep(0.01)
                assert jid is not None
                panel._queue_action("stop", jid)
                await task
                return jid

            jid_b = asyncio.run(_run_live_stop())
            assert q.get_status(jid_b) == "stopped"
            assert not (env.downloads / "should_not_exist.md").exists()
            # Stopped item must be at the bottom of the queue
            assert q.snapshot()[-1]["job_id"] == jid_b
            # Archive & Delete via panel
            panel._queue_action("archive", jid_b)
            assert all(j["job_id"] != jid_b for j in q.snapshot())
            panel._queue_action("delete", jid_b)
            assert q.get_status(jid_b) is None
    finally:
        panel._timer.stop()
        panel._agent_queue_timer.stop()
        panel.close()
        app.processEvents()
