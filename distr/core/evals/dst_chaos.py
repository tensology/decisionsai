"""Phase 2: Seeded Chaos Fault Injector for Everyday DST Simulations.

Randomly injects realistic real-world disruptions (slow vision/audit latency,
moved/deleted dropped files, stale 24h Telegram image caches, Whisper
hallucinations, and tight voice token caps) keyed to a reproducible RNG seed.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import random
from typing import Any

from distr.core.agent.tools.vision import image_generator as ig
from distr.core.evals.dst_sandbox import EverydayDSTSandbox


@dataclass(frozen=True)
class ChaosFaultProfile:
    seed: int
    stale_telegram_cache: bool
    move_old_dropped_file: bool
    vision_latency_sec: float
    audit_stall_sec: float
    whisper_hallucination: str
    voice_max_context_tokens: int
    omit_vision_prompt: bool


_HALLUCINATION_POOL = (
    "það það",
    "Það er allt í lagi",
    "こんにちは世界テスト",
    "you you you you",
    "the the the the",
)


def sample_chaos_profile(seed: int) -> ChaosFaultProfile:
    """Deterministically generate a realistic chaos profile for ``seed``."""
    rng = random.Random(int(seed))
    return ChaosFaultProfile(
        seed=int(seed),
        stale_telegram_cache=rng.choice([True, True, False]),
        move_old_dropped_file=rng.choice([True, True, False]),
        vision_latency_sec=round(rng.uniform(4.0, 22.0), 1),
        audit_stall_sec=round(rng.uniform(0.0, 35.0), 1),
        whisper_hallucination=rng.choice(_HALLUCINATION_POOL),
        voice_max_context_tokens=rng.choice([1200, 1800, 2400, 4096]),
        omit_vision_prompt=rng.choice([True, False]),
    )


def inject_pre_session_chaos(sandbox: EverydayDSTSandbox, profile: ChaosFaultProfile) -> dict[str, Any]:
    """Seed realistic messy state into the sandbox before a persona starts."""
    state: dict[str, Any] = {"profile": profile}

    # 1. Yesterday's Telegram gym image + generated render in cache
    old_gym = sandbox.create_sample_image(".decisions/cache/telegram_images/gym_original.jpg")
    old_render = sandbox.create_sample_image("Desktop/generated_gym_yesterday.png")
    if profile.stale_telegram_cache:
        ig.remember_image_context(uploaded_path=str(old_gym), generated_path=str(old_render))
        state["stale_gym"] = str(old_gym)
        state["stale_render"] = str(old_render)

    # 2. Earlier dropped image in Downloads that gets moved into Downloads/AI/
    old_drop = sandbox.create_sample_image("Downloads/2026-12-29 09.30.33.jpg")
    sandbox.drop_file_on_oracle(old_drop, is_image=True)
    if profile.move_old_dropped_file:
        moved_dir = sandbox.downloads / "AI"
        moved_dir.mkdir(parents=True, exist_ok=True)
        moved_path = moved_dir / old_drop.name
        old_drop.rename(moved_path)
        state["moved_from"] = str(old_drop)
        state["moved_to"] = str(moved_path)
    else:
        state["moved_from"] = str(old_drop)
        state["moved_to"] = str(old_drop)

    return state
