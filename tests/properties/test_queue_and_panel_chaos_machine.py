"""100x Chaos & Stateful Fuzz Suite for the Cross-Process Request Queue & Desktop Hot-Corner Panel.

Exercises:
1. Hypothesis RuleBasedStateMachine fuzzing arbitrary sequences of Telegram/Remote/Desktop
   requests, Pause, Resume, Stop (moves to bottom + greyed out), Complete, Archive, Delete,
   auto-archive at threshold, real Qt DevelopmentHotCornerPanel rendering, and macOS
   screenshot freeze chaos.
2. Live mid-flight Pause -> Resume and Stop against the REAL OpenAICompatibleLLMService
   ._generate_response() multi-round tool loop using deterministic asyncio.Event gates
   (no real-time sleep polling), proving panel controls actually pause, resume, and cancel
   live agent work.
"""
from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile

from hypothesis import settings as hyp_settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule
from PySide6 import QtWidgets

from distr.core.agent import job_queue as jq
from distr.core.evals.real_pipeline_harness import RealPipelineTestEnv, ScriptedStreamTurn
from distr.gui.development_hot_corner import DevelopmentHotCornerPanel


_TITLE_STRATEGY = st.text(
    alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd", "Zs")),
    min_size=3,
    max_size=60,
).filter(lambda s: bool(s.strip()))


class QueueAndPanelChaosMachine(RuleBasedStateMachine):
    """Stateful fuzzer driving AgentJobQueue + real DevelopmentHotCornerPanel simultaneously.

    Explicitly models auto_archive_every (default 5) so both normal queue ordering
    and threshold-based auto-archiving of completed/stopped/failed jobs are verified.
    """

    AUTO_ARCHIVE_EVERY = 5

    def __init__(self) -> None:
        super().__init__()
        self._app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        self._tmp = tempfile.TemporaryDirectory(prefix="queue_panel_chaos_")
        self._db = Path(self._tmp.name) / "chaos_queue.db"
        self._seq = 0
        self._orig_global = jq._GLOBAL_QUEUE
        self.queue = jq.AgentJobQueue(db_path=self._db, auto_archive_every=self.AUTO_ARCHIVE_EVERY)
        jq._GLOBAL_QUEUE = self.queue
        self.gui_queue = jq.AgentJobQueue(db_path=self._db, auto_archive_every=self.AUTO_ARCHIVE_EVERY)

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

    def _model_auto_archive(self) -> None:
        finished = [
            jid for jid, meta in self.expected.items()
            if meta["status"] in ("done", "failed", "stopped")
        ]
        if len(finished) >= self.AUTO_ARCHIVE_EVERY:
            for jid in finished:
                self.expected[jid]["status"] = "archived"

    @rule(
        channel=st.sampled_from(["telegram", "remote", "desktop"]),
        title=_TITLE_STRATEGY,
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
    def complete_active_request(self, data):
        candidates = [jid for jid, meta in self.expected.items() if meta["status"] in ("running", "paused")]
        if not candidates:
            return
        jid = data.draw(st.sampled_from(candidates))
        self.queue.finish_request(jid, status="done", summary="ok")
        self.expected[jid]["status"] = "done"
        self._model_auto_archive()
        self.panel._render_agent_queue()

    @rule(data=st.data())
    def stop_active_request(self, data):
        candidates = [jid for jid, meta in self.expected.items() if meta["status"] in ("running", "paused")]
        if not candidates:
            return
        jid = data.draw(st.sampled_from(candidates))
        self.panel._queue_action("stop", jid)
        self.expected[jid]["status"] = "stopped"
        self._model_auto_archive()
        assert self.queue.is_stopped(jid) is True

    @rule(data=st.data())
    def archive_stopped_request(self, data):
        candidates = [jid for jid, meta in self.expected.items() if meta["status"] in ("stopped", "done")]
        if not candidates:
            return
        jid = data.draw(st.sampled_from(candidates))
        self.panel._queue_action("archive", jid)
        self.expected[jid]["status"] = "archived"

    @rule(data=st.data())
    def delete_stopped_request(self, data):
        candidates = [jid for jid, meta in self.expected.items() if meta["status"] in ("stopped", "done")]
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

    @rule()
    def burst_finish_to_auto_archive_threshold(self):
        """Finish enough jobs to cross AUTO_ARCHIVE_EVERY and verify auto-archiving."""
        finished_now = sum(1 for m in self.expected.values() if m["status"] in ("done", "failed", "stopped"))
        needed = max(1, self.AUTO_ARCHIVE_EVERY - finished_now)
        for _ in range(needed):
            self._seq += 1
            jid = self.queue.track_request(f"Burst task {self._seq}", channel="telegram")
            self.queue.finish_request(jid, status="done", summary="ok")
            self.expected[jid] = {"status": "done", "channel": "telegram"}
            self._model_auto_archive()
        self.panel._render_agent_queue()

    @invariant()
    def queue_ordering_visibility_and_panel_match(self):
        snap = self.gui_queue.snapshot(limit=50)
        visible_expected = {jid for jid, m in self.expected.items() if m["status"] != "archived"}
        snap_ids = [item["job_id"] for item in snap]

        # 1. Archived & deleted items never appear; all non-archived items appear
        assert set(snap_ids) == visible_expected

        # 2. Active/paused items are never archived by auto_archive_completed
        for jid, meta in self.expected.items():
            if meta["status"] in ("running", "paused"):
                assert jid in snap_ids

        # 3. All stopped items MUST sit strictly after all active/paused items (at the bottom!)
        seen_stopped = False
        for item in snap:
            if item["status"] == "stopped":
                seen_stopped = True
            elif seen_stopped:
                raise AssertionError(
                    f"Active/non-stopped item {item['job_id']} ({item['status']}) appeared BELOW a stopped item!"
                )

        # 4. Real Qt panel stays visible below self.tree
        assert self.panel.agent_queue_box.isVisible()
        content_layout = self.panel._content.layout()
        assert content_layout.indexOf(self.panel.agent_queue_box) > content_layout.indexOf(self.panel.tree)


TestQueueAndPanelChaosMachine = QueueAndPanelChaosMachine.TestCase
TestQueueAndPanelChaosMachine.settings = hyp_settings(max_examples=20, stateful_step_count=14, deadline=None)


def test_real_llm_turn_honors_live_pause_resume_and_stop_from_panel(tmp_path, monkeypatch):
    """Proves clicking Pause -> Resume and Stop on the desktop panel actually pauses,
    resumes, and cancels a REAL running OpenAICompatibleLLMService._generate_response() turn
    using deterministic asyncio.Event synchronization (no real-time sleep polling)."""
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    db_file = tmp_path / "live_pause_stop.db"
    q = jq.AgentJobQueue(db_path=db_file, auto_archive_every=0)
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
        async def _run_pause_resume():
            first_chunk = asyncio.Event()
            release_stream = asyncio.Event()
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
                    on_first_chunk=first_chunk,
                    release_gate=release_stream,
                ),
                ScriptedStreamTurn(text_chunks=["Finished after resume."]),
            ]
            with RealPipelineTestEnv(
                turns_resume,
                is_telegram=True,
                use_real_loader=True,
                tool_names=["file_operations", "send_file_to_telegram", "call_domain_tool"],
            ) as env:
                env.service._messages.append({"role": "user", "content": "Create resumed_routine.md in Downloads"})
                task = asyncio.create_task(env.service._generate_response())
                await asyncio.wait_for(first_chunk.wait(), timeout=5.0)

                snap = q.snapshot()
                assert snap and snap[0]["channel"] == "telegram"
                assert snap[0]["status"] == "running"
                jid = snap[0]["job_id"]

                # Pause via panel while stream is deterministically gated, then resume
                panel._queue_action("pause", jid)
                assert q.is_paused(jid) is True
                panel._queue_action("resume", jid)
                assert q.is_paused(jid) is False

                release_stream.set()
                await asyncio.wait_for(task, timeout=5.0)
                assert (env.downloads / "resumed_routine.md").is_file()
                assert q.get_status(jid) == "done"
                return jid

        asyncio.run(_run_pause_resume())

        # --- Case B: Live Stop cancels round 2 before file write, greys out at bottom, then Archive/Delete ---
        async def _run_live_stop():
            first_chunk = asyncio.Event()
            release_stream = asyncio.Event()
            turns_stop = [
                ScriptedStreamTurn(
                    tool_calls=[
                        {
                            "id": "call_s1",
                            "name": "file_operations",
                            "arguments": {"operation": "list", "path": "my downloads"},
                        }
                    ],
                    on_first_chunk=first_chunk,
                    release_gate=release_stream,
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
            with RealPipelineTestEnv(
                turns_stop,
                is_telegram=True,
                use_real_loader=True,
                tool_names=["file_operations", "send_file_to_telegram", "call_domain_tool"],
            ) as env:
                env.service._messages.append({"role": "user", "content": "Do a slow multi-step task"})
                task = asyncio.create_task(env.service._generate_response())
                await asyncio.wait_for(first_chunk.wait(), timeout=5.0)

                running = [j for j in q.snapshot() if j["status"] == "running"]
                assert running
                jid = running[0]["job_id"]

                panel._queue_action("stop", jid)
                release_stream.set()
                await asyncio.wait_for(task, timeout=5.0)

                assert q.get_status(jid) == "stopped"
                assert not (env.downloads / "should_not_exist.md").exists()
                assert q.snapshot()[-1]["job_id"] == jid
                panel._queue_action("archive", jid)
                assert all(j["job_id"] != jid for j in q.snapshot())
                panel._queue_action("delete", jid)
                assert q.get_status(jid) is None
                return jid

        asyncio.run(_run_live_stop())
    finally:
        panel._timer.stop()
        panel._agent_queue_timer.stop()
        panel.close()
        app.processEvents()
