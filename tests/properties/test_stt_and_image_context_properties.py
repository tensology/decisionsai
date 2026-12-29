"""Property tests for image context freshness, vision path recovery, and STT hallucination guard.

Proves that:
1. Arbitrary sequences of image uploads, generated renders, and file deletions always keep
   load_image_context() fresh and never return deleted files.
2. VisionAnalyzerInput accepts omitted prompt without validation crash and
   _resolve_missing_image_path relocates files moved into arbitrary immediate subfolders.
3. is_suspicious_stt_hallucination catches generated Icelandic, non-Latin, and repeated-word
   Whisper hallucinations on English audio while never falsely flagging generated normal English.
"""
from __future__ import annotations

from unittest.mock import patch

from hypothesis import example, given, settings as hyp_settings
from hypothesis import strategies as st

from distr.core.agent.services.stt.whisper import is_suspicious_stt_hallucination
from distr.core.agent.tools.vision import image_generator as ig
from distr.core.agent.tools.vision.vision_analyzer import (
    VisionAnalyzerInput,
    _resolve_missing_image_path,
)

_SAFE_STEM = st.text(
    alphabet="abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789 _-",
    min_size=1,
    max_size=22,
).filter(lambda s: bool(s.strip()) and not s.strip().startswith("."))

_EXT = st.sampled_from([".png", ".jpg", ".jpeg", ".webp"])


@hyp_settings(max_examples=40, deadline=None)
@given(
    steps=st.lists(
        st.tuples(
            st.sampled_from(["upload", "generate", "delete_upload"]),
            _SAFE_STEM,
            _EXT,
            st.booleans(),
        ),
        min_size=1,
        max_size=6,
    )
)
@example(steps=[("upload", "gym_original", ".jpg", False), ("generate", "generated_render", ".png", False), ("upload", "Screenshot 2026-12-19 at 09.42.08", ".png", True)])
def test_image_context_supersedes_stale_render_on_new_upload(tmp_path_factory, steps):
    base = tmp_path_factory.mktemp("img_ctx")
    ctx_file = base / "last_image_context.json"
    with patch.object(ig, "_IMAGE_CONTEXT_FILE", ctx_file):
        expected_upload = None
        expected_gen = None
        for idx, (action, stem, ext, clear_gen) in enumerate(steps):
            fpath = base / f"{idx}_{stem.strip()}{ext}"
            if action == "upload":
                fpath.write_bytes(b"\x89PNG\r\n\x1a\n")
                ig.remember_image_context(uploaded_path=str(fpath), clear_generated=clear_gen)
                expected_upload = str(fpath)
                if clear_gen:
                    expected_gen = None
            elif action == "generate":
                fpath.write_bytes(b"\x89PNG\r\n\x1a\n")
                ig.remember_image_context(generated_path=str(fpath))
                expected_gen = str(fpath)
            elif action == "delete_upload" and expected_upload:
                from pathlib import Path as _P
                p = _P(expected_upload)
                if p.exists():
                    p.unlink()
                expected_upload = None

            loaded = ig.load_image_context()
            assert loaded.get("last_uploaded_image") == expected_upload
            assert loaded.get("last_generated_image") == expected_gen


@hyp_settings(max_examples=30, deadline=None)
@given(
    subfolder=_SAFE_STEM,
    filename=_SAFE_STEM,
    ext=_EXT,
)
@example(subfolder="AI", filename="2026-12-29 09.30.33", ext=".jpg")
def test_vision_analyzer_input_default_prompt_and_relocation(tmp_path_factory, subfolder, filename, ext):
    """Omitting prompt must not fail validation, and moved images in arbitrary subfolders are found."""
    base = tmp_path_factory.mktemp("reloc")
    fname = f"{filename.strip()}{ext}"
    inp = VisionAnalyzerInput(file_path=str(base / fname))
    assert isinstance(inp.prompt, str) and len(inp.prompt) > 5

    sub = base / subfolder.strip()
    sub.mkdir(exist_ok=True)
    moved = sub / fname
    moved.write_bytes(b"fakeimg")

    found = _resolve_missing_image_path(str(base / fname))
    assert found == str(moved)


_ICELANDIC_GARBAGE = st.builds(
    lambda pre, ch, post: f"{pre}{ch}{post}",
    st.text(alphabet="abcdefghijklmnopqrstuvwxyz ", min_size=0, max_size=12),
    st.sampled_from(["þ", "Þ", "ð", "Ð"]),
    st.text(alphabet="abcdefghijklmnopqrstuvwxyz ", min_size=1, max_size=12),
)

_NON_LATIN_GARBAGE = st.one_of(
    st.text(alphabet="あいうえおかきくけここんにちは世界テスト", min_size=3, max_size=18),
    st.text(alphabet="абвгдежзийклмнопрстуфхцчшщПриветмир", min_size=3, max_size=18),
    st.text(alphabet="αβγδεζηθικλμνξοπρστυφχψω", min_size=3, max_size=18),
)

_REPEATED_WORD_GARBAGE = st.builds(
    lambda word, count: " ".join([word] * count),
    st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=2, max_size=10),
    st.integers(min_value=4, max_value=8),
)


@hyp_settings(max_examples=50, deadline=None)
@given(garbage=st.one_of(_ICELANDIC_GARBAGE, _NON_LATIN_GARBAGE, _REPEATED_WORD_GARBAGE))
@example(garbage="það það")
@example(garbage="Það er allt í lagi")
@example(garbage="こんにちは世界テスト")
@example(garbage="Привет мир тест")
@example(garbage="you you you you")
@example(garbage="the the the the the")
@example(garbage="thank thank thank thank")
def test_stt_hallucination_guard_catches_foreign_and_repeated_garbage(garbage):
    assert is_suspicious_stt_hallucination(garbage, expected_lang="en") is True


_ENGLISH_WORD = st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=2, max_size=12)


@st.composite
def _normal_english_sentence(draw):
    words = draw(st.lists(_ENGLISH_WORD, min_size=1, max_size=12))
    # Guarantee no 4 identical consecutive words (that would legitimately be a repetition hallucination)
    cleaned = []
    run = 0
    for w in words:
        if cleaned and cleaned[-1] == w:
            run += 1
            if run >= 3:
                continue
        else:
            run = 1
        cleaned.append(w)
    punct = draw(st.sampled_from(["", ".", "?", "!"]))
    return " ".join(cleaned) + punct


@hyp_settings(max_examples=50, deadline=None)
@given(sentence=_normal_english_sentence())
@example(sentence="Extract the routine from that screenshot and save it as an MD file in my Downloads folder.")
@example(sentence="Can you send me a Google Maps link from Plumstead to Sea Point?")
@example(sentence="Paste last dictation.")
@example(sentence="Change the roof to green shade cloth on the courtyard gym photo.")
@example(sentence="Yes, that looks good, thanks!")
@example(sentence="12 Main Road, Rondebosch, Cape Town.")
@example(sentence="")
def test_stt_hallucination_guard_allows_normal_english(sentence):
    assert is_suspicious_stt_hallucination(sentence, expected_lang="en") is False
