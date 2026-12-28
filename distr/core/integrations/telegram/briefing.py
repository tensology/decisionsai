"""Phase 3: Hands-free Morning & Commute Audio Briefing builder for Telegram Mobile OS."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Mapping, Optional, Sequence

from distr.core.agent.services.live.flight_plan import flight_plan_manager
from distr.core.comms import get_comms_gateway, sanitize_owner_text


@dataclass(frozen=True)
class BriefingBundle:
    text: str
    spoken_text: str
    audio_file_path: Optional[str] = None
    reply_markup: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)


def _clean_briefing_item(value: Any, *, max_chars: int = 240) -> str:
    return sanitize_owner_text(str(value or ""), max_chars=max_chars)


def _ensure_period(text: str) -> str:
    clean = str(text or "").strip()
    if not clean:
        return ""
    return clean if clean[-1] in ".!?" else clean + "."


def build_commute_briefing(
    *,
    flight_manager: Any = None,
    highlights: Optional[Sequence[str]] = None,
    blockers: Optional[Sequence[str]] = None,
    synthesizer: Optional[Callable[[str], Optional[str]]] = None,
    now: Optional[datetime] = None,
    include_digest: bool = True,
) -> BriefingBundle:
    """Compile a concise spoken + readable mobile briefing with inline control buttons."""
    fm = flight_manager if flight_manager is not None else flight_plan_manager
    ts = now or datetime.now()
    hour = ts.hour
    greeting = "Good morning" if hour < 12 else ("Good afternoon" if hour < 18 else "Good evening")

    st = fm.status() if fm is not None else {"active_count": 0, "active": []}
    active = list(st.get("active") or [])
    hi_list = [clean for x in (highlights or ()) if (clean := _clean_briefing_item(x))]
    bl_list = [clean for x in (blockers or ()) if (clean := _clean_briefing_item(x))]

    digest_items: list[str] = []
    if include_digest:
        try:
            raw_digest = get_comms_gateway().consume_digest_items()
        except Exception:
            raw_digest = []
        seen_digest: set[str] = set()
        for entry in raw_digest:
            item_text = _clean_briefing_item(
                entry.get("text") if isinstance(entry, Mapping) else entry,
                max_chars=260,
            )
            if not item_text:
                continue
            key = item_text.casefold()
            if key in seen_digest:
                continue
            seen_digest.add(key)
            digest_items.append(item_text)

    # Spoken prose (clean, natural, zero markdown symbols)
    spoken_parts: list[str] = [f"{greeting}."]
    if active:
        names = ", ".join(
            _clean_briefing_item(p.get("title") or p.get("plan_id"), max_chars=80).rstrip(".")
            for p in active[:3]
        )
        spoken_parts.append(f"You have {len(active)} active flight plan{'s' if len(active) != 1 else ''} running: {names}.")
    else:
        spoken_parts.append("No background flight plans are running right now.")

    if hi_list:
        spoken_parts.append("Updates: " + " ".join(_ensure_period(item) for item in hi_list[:4]))
    if digest_items:
        spoken_parts.append("In the background: " + " ".join(_ensure_period(item) for item in digest_items[:5]))
    if bl_list:
        spoken_parts.append(
            f"{len(bl_list)} item{'s' if len(bl_list) != 1 else ''} need your input: "
            + " ".join(_ensure_period(item) for item in bl_list[:3])
        )
    else:
        spoken_parts.append("Nothing is blocked waiting on you.")

    spoken_text = sanitize_owner_text(" ".join(spoken_parts), max_chars=2000)

    # Compact readable text card underneath the voice bubble
    text_lines = [f"Briefing ({ts.strftime('%H:%M')})"]
    text_lines.append(f"- Active Flight Plans: {len(active)}")
    for p in active[:3]:
        plan_title = _clean_briefing_item(p.get("title") or p.get("plan_id"), max_chars=100).rstrip(".")
        text_lines.append(
            f"  * {plan_title} [{p.get('state')}] ({p.get('steps_used', 0)} steps, ${p.get('usd_spent', 0.0):.2f})"
        )
    if hi_list:
        text_lines.append("- Updates:")
        for item in hi_list[:5]:
            text_lines.append(f"  * {item}")
    if digest_items:
        text_lines.append("- Background Digest:")
        for item in digest_items[:8]:
            text_lines.append(f"  * {item}")
    if bl_list:
        text_lines.append("- Needs You:")
        for item in bl_list[:5]:
            text_lines.append(f"  * {item}")
    text = "\n".join(text_lines)

    audio_path: Optional[str] = None
    if synthesizer is not None:
        try:
            audio_path = synthesizer(spoken_text)
        except Exception:
            audio_path = None

    markup = {
        "inline_keyboard": [
            [
                {"text": "Peek Screen", "callback_data": "flight:peek"},
                {"text": "Flight Status", "callback_data": "flight:status"},
            ],
            [
                {"text": "Pause All", "callback_data": "flight:pause_all"},
                {"text": "Stop All", "callback_data": "flight:stop_all"},
            ],
        ]
    }
    return BriefingBundle(
        text=text,
        spoken_text=spoken_text,
        audio_file_path=audio_path,
        reply_markup=markup,
        metadata={
            "active_plans": len(active),
            "highlights": len(hi_list),
            "blockers": len(bl_list),
            "digest_items": len(digest_items),
        },
    )


__all__ = ["BriefingBundle", "build_commute_briefing"]
