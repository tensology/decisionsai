"""Property tests for image context freshness, vision path recovery, and STT hallucination guard.

Proves that:
1. Dropping or uploading a new image always supersedes stale generated renders
   and deleted files never poison ``load_image_context()``.
2. ``VisionAnalyzerInput`` accepts omitted ``prompt`` without validation crash and
   ``_resolve_missing_image_path`` relocates files moved into immediate subfolders.
3. ``is_suspicious_stt_hallucination`` catches Icelandic/non-Latin/repeated-word Whisper
   hallucinations on English audio while never falsely flagging normal English sentences.
"""
from __future__ import annotations

from unittest.mock import patch

from hypothesis import given, settings as hyp_settings
from hypothesis import strategies as st

from distr.core.agent.services.stt.whisper import is_suspicious_stt_hallucination
from distr.core.agent.tools.vision import image_generator as ig
from distr.core.agent.tools.vision.vision_analyzer import (
    VisionAnalyzerInput,
    _resolve_missing_image_path,
)


@hyp_settings(max_examples=30, deadline=None)
@given(
    clear_gen=st.booleans(),
    delete_old=st.booleans(),
)
def test_image_context_supersedes_stale_render_on_new_upload(tmp_path_factory, clear_gen, delete_old):
    base = tmp_path_factory.mktemp("img_ctx")
    ctx_file = base / "last_image_context.json"
    with patch.object(ig, "_IMAGE_CONTEXT_FILE", ctx_file):
        gym_img = base / "gym_original.jpg"
        gen_img = base / "generated_render.png"
        routine_img = base / "Screenshot 2026-12-19 at 09.42.08.png"
        for p in (gym_img, gen_img, routine_img):
            p.write_bytes(b"\x89PNG\r\n\x1a\n")

        ig.remember_image_context(uploaded_path=str(gym_img), generated_path=str(gen_img))
        loaded = ig.load_image_context()
        assert loaded["last_uploaded_image"] == str(gym_img)
        assert loaded["last_generated_image"] == str(gen_img)

        if delete_old:
            gym_img.unlink()

        ig.remember_image_context(uploaded_path=str(routine_img), clear_generated=clear_gen)
        loaded2 = ig.load_image_context()
        assert loaded2["last_uploaded_image"] == str(routine_img)
        if clear_gen:
            assert "last_generated_image" not in loaded2
        else:
            assert loaded2.get("last_generated_image") == str(gen_img)


def test_vision_analyzer_input_default_prompt_and_relocation(tmp_path):
    """Omitting prompt must not fail validation, and moved images in subfolders are found."""
    inp = VisionAnalyzerInput(file_path=str(tmp_path / "pic.png"))
    assert isinstance(inp.prompt, str) and len(inp.prompt) > 5

    sub = tmp_path / "AI"
    sub.mkdir()
    moved = sub / "2026-12-29 09.30.33.jpg"
    moved.write_bytes(b"fakejpg")

    old_path = str(tmp_path / "2026-12-29 09.30.33.jpg")
    found = _resolve_missing_image_path(old_path)
    assert found == str(moved)


@hyp_settings(max_examples=40, deadline=None)
@given(
    garbage=st.sampled_from(
        [
            "það það",
            "Það er allt í lagi",
            "こんにちは世界テスト",
            "Привет мир тест",
            "you you you you",
            "the the the the the",
            "thank thank thank thank",
        ]
    )
)
def test_stt_hallucination_guard_catches_foreign_and_repeated_garbage(garbage):
    assert is_suspicious_stt_hallucination(garbage, expected_lang="en") is True


@hyp_settings(max_examples=40, deadline=None)
@given(
    sentence=st.sampled_from(
        [
            "Extract the routine from that screenshot and save it as an MD file in my Downloads folder.",
            "Can you send me a Google Maps link from Plumstead to Sea Point?",
            "Paste last dictation.",
            "Change the roof to green shade cloth on the courtyard gym photo.",
            "Yes, that looks good, thanks!",
            "12 Main Road, Rondebosch, Cape Town.",
            "",
        ]
    )
)
def test_stt_hallucination_guard_allows_normal_english(sentence):
    assert is_suspicious_stt_hallucination(sentence, expected_lang="en") is False
