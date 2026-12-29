"""Phase 4: Deterministic replay test runner for tests/replay/corpus/everyday/*.json."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from distr.core.agent.tools.vision import image_generator as ig
from distr.core.evals.dst_invariants import check_turn_invariants
from distr.core.evals.dst_sandbox import EverydayDSTSandbox

_CORPUS_DIR = Path(__file__).parent / "corpus" / "everyday"


def _substitute_home(obj, home: str):
    if isinstance(obj, str):
        return obj.replace("{HOME}", home)
    if isinstance(obj, list):
        return [_substitute_home(item, home) for item in obj]
    if isinstance(obj, dict):
        return {k: _substitute_home(v, home) for k, v in obj.items()}
    return obj


def _corpus_files() -> list[Path]:
    if not _CORPUS_DIR.is_dir():
        return []
    return sorted(
        p for p in _CORPUS_DIR.glob("*.json")
        if p.name != "harvested_summary.json"
    )


@pytest.mark.parametrize("corpus_file", _corpus_files(), ids=lambda p: p.stem)
def test_everyday_replay_corpus_case(corpus_file: Path):
    case = json.loads(corpus_file.read_text(encoding="utf-8"))
    seed = int(case.get("seed", 1))

    with EverydayDSTSandbox(seed=seed) as sb:
        if case.get("kind") == "stt_hallucination_replay":
            calls, text = sb.run_stt_clip(
                auto_detect_text=case["auto_detect_text"],
                pinned_en_text=case["pinned_en_text"],
                expected_lang=case.get("expected_lang", "en"),
            )
            assert calls == ["", case.get("expected_lang", "en")]
            assert text == case["pinned_en_text"]
            return

        setup = case.get("setup") or {}
        if setup.get("stale_telegram_image") and setup.get("stale_generated_image"):
            stale_tg = sb.create_sample_image(setup["stale_telegram_image"])
            stale_gen = sb.create_sample_image(setup["stale_generated_image"])
            ig.remember_image_context(uploaded_path=str(stale_tg), generated_path=str(stale_gen))

        if setup.get("moved_old_file_from") and setup.get("moved_old_file_to"):
            moved = sb.create_sample_image(setup["moved_old_file_to"])
            assert moved.is_file()

        if setup.get("dropped_image"):
            dropped = sb.create_sample_image(setup["dropped_image"])
            sb.drop_file_on_oracle(dropped, is_image=True)

        planned = _substitute_home(case.get("planned_tools") or [], str(sb.home))
        trace = sb.run_turn(
            user_prompt=case["user_prompt"],
            surface=case.get("surface", "desktop_voice"),
            planned_tools=planned,
        )
        violations = check_turn_invariants(sb, trace)
        assert violations == [], f"Replay {corpus_file.name} violated invariants: {violations}"

        if case.get("expected_artifact"):
            expected = sb.home / case["expected_artifact"]
            assert expected.is_file(), f"Expected artifact missing: {expected}"
