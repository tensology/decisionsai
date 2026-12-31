"""Keep background maintenance from competing with desktop speech."""
import threading
from unittest.mock import Mock


def test_recommendations_bound_their_own_context(monkeypatch):
    import ollama
    from distr.core.services import model_recommendations as recommendations

    client = Mock()
    client.chat.return_value = {"message": {"content": "ok"}}
    monkeypatch.setattr(ollama, "Client", lambda: client)
    assert recommendations._call_ollama("qwen4", "test") == "ok"
    request = client.chat.call_args.kwargs
    assert request["model"] == "qwen4"
    assert request["options"]["num_ctx"] == 8192
    assert request["options"]["num_predict"] < request["options"]["num_ctx"]


def test_screen_cache_writes_only_on_geometry_change(monkeypatch):
    from distr.core import screen_utils

    class Cache(dict):
        writes = 0

        def __setitem__(self, key, value):
            self.writes += 1
            super().__setitem__(key, value)

    cache = Cache()
    monkeypatch.setattr(screen_utils, "_screen_info_cache", cache)
    for x in (0, 0, 100, 100):
        screen_utils.update_screen_info_cache([dict(
            screen_name="Desktop", screen_number=1, scale_factor=1,
            geometry=dict(x=x, y=0, width=800, height=600),
        )])
    assert cache.writes == 2
    assert cache["screens"][0]["geometry"]["x"] == 100


def test_slow_maintenance_does_not_block_or_overlap_scheduler_ticks(monkeypatch):
    from distr.app import workflow
    from distr.core.workflow import scheduler
    from distr.core.automation import scheduler as automations

    monkeypatch.setattr(scheduler, "get_due_scheduled_workflows", lambda: [])
    monkeypatch.setattr(automations, "get_due_automations", lambda: [])
    update = Mock()
    monkeypatch.setattr(scheduler, "apply_workflow_scheduler_timer_interval", update)
    started, release = threading.Event(), threading.Event()
    workers = []

    def sweep():
        workers.append(threading.current_thread())
        started.set()
        release.wait(2)

    monkeypatch.setattr(workflow, "_sweep_workflow_threads", sweep)
    app = workflow.WorkflowOrchestrationMixin()
    try:
        app._run_workflow_scheduled()
        assert started.wait(1)
        app._run_workflow_scheduled()
        assert update.call_count == 2
        assert workers == [app._maintenance_worker]
        assert workers[0].is_alive()
    finally:
        release.set()
        for worker in workers:
            worker.join(2)


def test_starting_helper_uses_one_speaker_until_utterance_ends(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock
    from distr.core.agent.macos_vpio_transport import MacOsVpioAudioTransport

    t = MacOsVpioAudioTransport(vad_enabled=False, helper_binary="test")
    t._proc = Mock(returncode=None)
    t._proc.stdin.drain = AsyncMock()
    t._output._volume = 1.0
    speaker = Mock()

    def open_speaker():
        t._live_speaker_sink = speaker
        return speaker

    monkeypatch.setattr(t, "_ensure_live_speaker_sink", open_speaker)

    async def scenario():
        t._helper_starting = True
        assert await t._send_audio(b"ab")
        t._helper_starting = False
        assert await t._send_audio(b"cd")
        t._proc.stdin.write.assert_not_called()
        assert [c.args[0] for c in speaker.write.call_args_list] == [b"ab", b"cd"]
        t._release_fallback()
        speaker.close.assert_called_once()
        assert await t._send_audio(b"ef")
        t._proc.stdin.write.assert_called_once()

    asyncio.run(scenario())


def test_no_mouth_events_if_speaker_write_fails(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from distr.core.agent.macos_vpio_transport import MacOsVpioAudioTransport

    t = MacOsVpioAudioTransport(vad_enabled=False, helper_binary="test")
    monkeypatch.setattr(t, "_ensure_live_speaker_sink", lambda: None)
    out = t.output()
    out._level_tap = Mock()
    out._emit = Mock()
    frame = SimpleNamespace(audio=b"ab" * 960, sample_rate=48000, num_channels=1)
    asyncio.run(out._write(frame))
    out._level_tap.feed.assert_not_called()
    out._level_tap.schedule.assert_not_called()
    out._emit.assert_not_called()
