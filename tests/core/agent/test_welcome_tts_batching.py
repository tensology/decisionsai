import asyncio


def test_welcome_message_pushes_single_text_frame_for_tts_batching(monkeypatch):
    from distr.core.agent import libs
    from distr.core.agent.services.llm.core_mixin import LLMSharedMixin

    class TextFrame:
        def __init__(self, text=""):
            self.text = text

    monkeypatch.setattr(libs, "TextFrame", TextFrame)

    class WelcomeFake(LLMSharedMixin):
        def __init__(self):
            self._cancelled = False
            self._speaker_enabled = True
            self._FrameProcessor__started = True
            self._pipeline_direction = object()
            self._messages = []
            self.pushed = []

        async def _build_welcome_sentences(self, agent_name):
            return ["Hello there.", "I am ready.", "What shall we do next?"]

        async def push_frame(self, frame, direction=None):
            self.pushed.append(frame)

        def _apply_context_window(self):
            pass

    service = WelcomeFake()
    asyncio.run(service.send_welcome_message("Heart"))

    text_frames = [frame for frame in service.pushed if isinstance(frame, TextFrame)]
    assert [frame.text for frame in text_frames] == [
        "Hello there. I am ready. What shall we do next?"
    ]


def test_default_welcome_greeting_uses_excited_prosody_and_strips_for_history(monkeypatch):
    from distr.core.agent import libs
    from distr.core.agent.services.llm.core_mixin import LLMSharedMixin
    from distr.core.agent.services.tts.prosody import has_prosody_tags

    class TextFrame:
        def __init__(self, text=""):
            self.text = text

    monkeypatch.setattr(libs, "TextFrame", TextFrame)

    class WelcomeDefaultFake(LLMSharedMixin):
        def __init__(self):
            self._cancelled = False
            self._speaker_enabled = True
            self._FrameProcessor__started = True
            self._pipeline_direction = object()
            self._messages = []
            self.pushed = []
            self.event_queue = object()
            self._is_hands_free = False

        async def push_frame(self, frame, direction=None):
            self.pushed.append(frame)

        def _apply_context_window(self):
            pass

    service = WelcomeDefaultFake()
    asyncio.run(service.send_welcome_message("Heart"))

    text_frames = [frame for frame in service.pushed if isinstance(frame, TextFrame)]
    assert len(text_frames) == 1
    spoken = text_frames[0].text
    assert "<excited>" in spoken
    assert "<chuckle>" in spoken or "<laugh>" in spoken
    assert has_prosody_tags(spoken)

    # Message history stays clean without inline prosody tags.
    assert len(service._messages) == 1
    assert not has_prosody_tags(service._messages[0]["content"])
    assert "<" not in service._messages[0]["content"]


def test_welcome_greeting_uses_llm_generation_when_available(monkeypatch):
    from distr.core.agent import libs
    from distr.core.agent.services.llm.core_mixin import LLMSharedMixin
    from distr.core.agent.services.tts.prosody import has_prosody_tags

    class TextFrame:
        def __init__(self, text=""):
            self.text = text

    monkeypatch.setattr(libs, "TextFrame", TextFrame)

    class WelcomeGeneratedFake(LLMSharedMixin):
        def __init__(self):
            self._cancelled = False
            self._speaker_enabled = True
            self._FrameProcessor__started = True
            self._pipeline_direction = object()
            self._messages = []
            self.pushed = []
            self.event_queue = object()
            self._is_hands_free = False
            self._persona = "Sharp, dry humor, loyal sidekick."
            self.seen_prompt = ""

        async def _generate_welcome_greeting(self, prompt: str) -> str:
            self.seen_prompt = prompt
            return '"<excited>Oh, there you are!</excited> <laugh> Ready to break production before lunch?"'

        async def push_frame(self, frame, direction=None):
            self.pushed.append(frame)

        def _apply_context_window(self):
            pass

    service = WelcomeGeneratedFake()
    asyncio.run(service.send_welcome_message("Heart"))

    assert "Sharp, dry humor" in service.seen_prompt
    text_frames = [frame for frame in service.pushed if isinstance(frame, TextFrame)]
    assert len(text_frames) == 1
    assert "<excited>Oh, there you are!</excited> <laugh>" in text_frames[0].text
    assert not text_frames[0].text.startswith('"')
    assert len(service._messages) == 1
    assert not has_prosody_tags(service._messages[0]["content"])
    assert "Oh, there you are!" in service._messages[0]["content"]


def test_welcome_greeting_falls_back_on_credits_error_timeout_and_bad_output():
    from distr.core.agent.services.llm.core_mixin import LLMSharedMixin
    from distr.core.agent.services.tts.prosody import has_prosody_tags

    class CreditOutFake(LLMSharedMixin):
        event_queue = object()
        _is_hands_free = False

        async def _generate_welcome_greeting(self, prompt: str) -> str:
            raise RuntimeError("402 Payment Required: insufficient credits")

    class TimeoutFake(LLMSharedMixin):
        event_queue = object()
        _is_hands_free = False
        _WELCOME_GREETING_TIMEOUT_SEC = 0.05

        async def _generate_welcome_greeting(self, prompt: str) -> str:
            await asyncio.sleep(0.5)
            return "<excited>Too late!</excited>"

    class ErrorTextFake(LLMSharedMixin):
        event_queue = object()
        _is_hands_free = False

        async def _generate_welcome_greeting(self, prompt: str) -> str:
            return "Error: insufficient credits for this request."

    for svc in (CreditOutFake(), TimeoutFake(), ErrorTextFake()):
        sentences = asyncio.run(svc._build_welcome_sentences("Heart"))
        joined = " ".join(sentences)
        assert "<excited>" in joined
        assert has_prosody_tags(joined)
        assert "insufficient credits" not in joined.lower()


def test_fallback_welcome_greeting_avoids_back_to_back_repeats():
    from distr.core.agent.services.llm.mixins.turn_activation import TurnActivationMixin

    prev = None
    for _ in range(12):
        current = " ".join(TurnActivationMixin._fallback_welcome_sentences("Paul"))
        assert current != prev
        prev = current
