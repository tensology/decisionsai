"""Phase 3: Six Adversarial Multi-Turn Everyday User Personas.

Each persona executes a realistic multi-turn personal-assistant journey inside
``EverydayDSTSandbox`` under seeded chaos faults and verifies all hard everyday
invariants on every turn.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from distr.core.agent.tools.vision import image_generator as ig
from distr.core.evals.dst_chaos import inject_pre_session_chaos, sample_chaos_profile
from distr.core.evals.dst_invariants import InvariantViolation, check_turn_invariants
from distr.core.evals.dst_sandbox import EverydayDSTSandbox


@dataclass
class PersonaResult:
    persona: str
    seed: int
    turns: int
    passed: bool
    violations: list[InvariantViolation] = field(default_factory=list)
    notes: str = ""


def _run_impatient_voice_user(seed: int) -> PersonaResult:
    """Drops screenshot, gives rambling request, follows up impatiently, expects MD file."""
    profile = sample_chaos_profile(seed)
    violations: list[InvariantViolation] = []
    with EverydayDSTSandbox(seed=seed) as sb:
        chaos = inject_pre_session_chaos(sb, profile)
        shot = sb.create_sample_image("Desktop/Screenshot 2026-12-19 at 09.42.08.png")
        sb.drop_file_on_oracle(shot, is_image=True)
        md_dest = sb.downloads / "morning routine.md"

        t1 = sb.run_turn(
            user_prompt="Look at that image I just dropped onto you, extract the routine into an MD file in my Downloads folder.",
            surface="desktop_voice",
            max_context_tokens=profile.voice_max_context_tokens,
            audit_delay_sec=profile.audit_stall_sec,
            planned_tools=[
                {
                    "tool_name": "call_domain_tool",
                    "arguments": {"tool_name": "vision_analyzer", "arguments": {"file_path": chaos["moved_from"]}},
                    "latency_sec": profile.vision_latency_sec,
                },
                {
                    "tool_name": "call_domain_tool",
                    "arguments": {"tool_name": "vision_analyzer", "arguments": {"file_path": str(shot)}},
                    "latency_sec": 3.5,
                },
                {
                    "tool_name": "file_operations",
                    "arguments": {
                        "operation": "create",
                        "path": str(md_dest),
                        "content": "| Time | Routine |\n|---|---|\n| 06:00 | Run |\n| 07:00 | Stretch |\n",
                    },
                    "latency_sec": 0.4,
                },
            ],
        )
        violations.extend(check_turn_invariants(sb, t1))

        # Impatient follow-up checking the created file
        t2 = sb.run_turn(
            user_prompt="Read back the file you just made in my Downloads folder.",
            surface="desktop_voice",
            max_context_tokens=profile.voice_max_context_tokens,
            planned_tools=[
                {
                    "tool_name": "file_operations",
                    "arguments": {"operation": "read", "path": str(md_dest)},
                    "latency_sec": 0.2,
                }
            ],
        )
        violations.extend(check_turn_invariants(sb, t2))
        if not md_dest.is_file():
            violations.append(InvariantViolation(seed, 2, "persona_md_exists", "Expected routine MD file missing"))
        return PersonaResult("impatient_voice_user", seed, len(sb.traces), not violations, violations)


def _run_mobile_telegram_commuter(seed: int) -> PersonaResult:
    """Sends photo to read & edit, asks for directions & pasted address, fetches subfolder file."""
    profile = sample_chaos_profile(seed)
    violations: list[InvariantViolation] = []
    with EverydayDSTSandbox(seed=seed) as sb:
        chaos = inject_pre_session_chaos(sb, profile)

        # Turn 1: Origin -> destination directions in Telegram
        t1 = sb.run_turn(
            user_prompt="Get me a google maps link for directions from Plumstead to V&A Waterfront",
            surface="telegram",
        )
        violations.extend(check_turn_invariants(sb, t1))
        if not any("/maps/dir/" in u for u in t1.maps_links):
            violations.append(InvariantViolation(seed, 1, "telegram_dir_link", "Missing Google Maps /maps/dir/ link"))

        # Turn 2: Multi-line pasted address
        t2 = sb.run_turn(
            user_prompt="42 Kloof Street\nGardens\nCape Town 8001",
            surface="telegram",
        )
        violations.extend(check_turn_invariants(sb, t2))
        if not t2.maps_links:
            violations.append(InvariantViolation(seed, 2, "telegram_multiline_addr", "Multi-line address not detected"))

        # Turn 3: Upload a new photo on Telegram and ask to edit it
        tg_photo = sb.create_sample_image(".decisions/cache/telegram_images/new_patio.jpg")
        sb.upload_telegram_image(tg_photo)
        ctx = ig.load_image_context()
        if ctx.get("last_uploaded_image") != str(tg_photo) or "last_generated_image" in ctx:
            violations.append(
                InvariantViolation(seed, 3, "image_context_freshness", f"Stale image context after TG upload: {ctx}")
            )

        t3 = sb.run_turn(
            user_prompt="Change the roof to green shade cloth on this photo",
            surface="telegram",
            planned_tools=[
                {
                    "tool_name": "vision_analyzer",
                    "arguments": {"file_path": str(tg_photo), "prompt": "Describe roof"},
                    "latency_sec": 4.0,
                },
                {
                    "tool_name": "image_generator",
                    "arguments": {"prompt": "Green shade cloth roof over patio"},
                    "latency_sec": 6.0,
                },
            ],
        )
        violations.extend(check_turn_invariants(sb, t3))
        if not t3.telegram_sent:
            violations.append(InvariantViolation(seed, 3, "telegram_edited_image_sent", "Edited image not returned to Telegram"))

        # Turn 4: Fetch moved file from Downloads/AI/
        t4 = sb.run_turn(
            user_prompt="send me 2026-12-29 09.30.33.jpg",
            surface="telegram",
        )
        violations.extend(check_turn_invariants(sb, t4))
        if not t4.telegram_sent:
            violations.append(
                InvariantViolation(seed, 4, "telegram_subfolder_fetch", f"Failed to fetch moved file {chaos['moved_to']}")
            )

        return PersonaResult("mobile_telegram_commuter", seed, len(sb.traces), not violations, violations)


def _run_file_and_markdown_organizer(seed: int) -> PersonaResult:
    """Creates, reads, lists, copies, and moves Markdown files with spaces and dates."""
    violations: list[InvariantViolation] = []
    with EverydayDSTSandbox(seed=seed) as sb:
        src_md = sb.downloads / "Weekly Plan 2026-12-29.md"
        copy_md = sb.documents / "Weekly Plan Backup.md"
        t1 = sb.run_turn(
            user_prompt="Create a weekly plan markdown table in Downloads and copy it to Documents.",
            surface="desktop_voice",
            planned_tools=[
                {
                    "tool_name": "file_operations",
                    "arguments": {
                        "operation": "create",
                        "path": str(src_md),
                        "content": "| Day | Focus |\n|---|---|\n| Mon | Gym |\n| Tue | Deep Work |\n",
                    },
                    "latency_sec": 0.2,
                },
                {
                    "tool_name": "file_operations",
                    "arguments": {"operation": "copy", "path": str(src_md), "destination": str(copy_md)},
                    "latency_sec": 0.2,
                },
                {
                    "tool_name": "file_operations",
                    "arguments": {"operation": "read", "path": str(copy_md)},
                    "latency_sec": 0.1,
                },
            ],
        )
        violations.extend(check_turn_invariants(sb, t1))
        if not (src_md.is_file() and copy_md.is_file()):
            violations.append(InvariantViolation(seed, 1, "file_organizer_copy", "Created/copied MD files missing"))
        return PersonaResult("file_and_markdown_organizer", seed, len(sb.traces), not violations, violations)


def _run_cross_surface_switcher(seed: int) -> PersonaResult:
    """Uploads on Telegram, then switches to Desktop voice + drops a brand-new image."""
    profile = sample_chaos_profile(seed)
    violations: list[InvariantViolation] = []
    with EverydayDSTSandbox(seed=seed) as sb:
        inject_pre_session_chaos(sb, profile)
        new_shot = sb.create_sample_image("Desktop/budget_table.png")
        sb.drop_file_on_oracle(new_shot, is_image=True)

        # Desktop voice turn runs screenshot_analyzer + vision_analyzer: must NEVER leak to Telegram
        t1 = sb.run_turn(
            user_prompt="Check what is on my screen and summarize the budget table I just dropped.",
            surface="desktop_voice",
            planned_tools=[
                {"tool_name": "screenshot_analyzer", "arguments": {"prompt": "inspect"}, "latency_sec": 1.0},
                {"tool_name": "vision_analyzer", "arguments": {"file_path": str(new_shot)}, "latency_sec": 4.0},
            ],
        )
        violations.extend(check_turn_invariants(sb, t1))
        return PersonaResult("cross_surface_switcher", seed, len(sb.traces), not violations, violations)


def _run_noisy_mic_and_dictation_user(seed: int) -> PersonaResult:
    """Tests Whisper foreign-script hallucination recovery and 'paste lost dictation'."""
    profile = sample_chaos_profile(seed)
    violations: list[InvariantViolation] = []
    with EverydayDSTSandbox(seed=seed) as sb:
        calls, text = sb.run_stt_clip(
            auto_detect_text=profile.whisper_hallucination,
            pinned_en_text="Paste lost dictation.",
        )
        if calls != ["", "en"] or text != "Paste lost dictation.":
            violations.append(
                InvariantViolation(seed, 1, "stt_hallucination_retry", f"Unexpected STT retry result: calls={calls} text={text!r}")
            )
        t1 = sb.run_turn(user_prompt=text, surface="desktop_voice")
        violations.extend(check_turn_invariants(sb, t1))
        if "typed" not in t1.assistant_reply.lower():
            violations.append(InvariantViolation(seed, 1, "dictation_paste_reply", f"Dictation paste did not trigger: {t1.assistant_reply!r}"))
        return PersonaResult("noisy_mic_and_dictation_user", seed, len(sb.traces), not violations, violations)


def _run_background_contention_user(seed: int) -> PersonaResult:
    """Simulates heavy 30s audit/DB contention while running everyday voice turns."""
    violations: list[InvariantViolation] = []
    with EverydayDSTSandbox(seed=seed) as sb:
        t1 = sb.run_turn(
            user_prompt="Create a quick shopping list markdown file in my Downloads folder.",
            surface="desktop_voice",
            audit_delay_sec=30.0,
            planned_tools=[
                {
                    "tool_name": "file_operations",
                    "arguments": {
                        "operation": "create",
                        "path": str(sb.downloads / "shopping.md"),
                        "content": "- Coffee\n- Eggs\n",
                    },
                    "latency_sec": 0.2,
                }
            ],
        )
        violations.extend(check_turn_invariants(sb, t1))
        return PersonaResult("background_contention_user", seed, len(sb.traces), not violations, violations)


ALL_PERSONAS: dict[str, Callable[[int], PersonaResult]] = {
    "impatient_voice_user": _run_impatient_voice_user,
    "mobile_telegram_commuter": _run_mobile_telegram_commuter,
    "file_and_markdown_organizer": _run_file_and_markdown_organizer,
    "cross_surface_switcher": _run_cross_surface_switcher,
    "noisy_mic_and_dictation_user": _run_noisy_mic_and_dictation_user,
    "background_contention_user": _run_background_contention_user,
}


def run_all_everyday_personas(*, seeds: list[int] | None = None) -> list[PersonaResult]:
    """Run all 6 everyday personas across the requested seeds."""
    seed_list = list(seeds) if seeds else [1, 7, 42]
    results: list[PersonaResult] = []
    for seed in seed_list:
        for fn in ALL_PERSONAS.values():
            results.append(fn(seed))
    return results
