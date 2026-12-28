"""Ghost Lock-On Confirmation Preview & Live HUD Telemetry for BaseJump Live (Phase 3).

Provides:
1. `GhostLockOnPreview`: renders a pulsing target reticle + high-contrast confirmation card
   over any `SafetyGate` `confirm`-tier control (e.g., `pay`, `delete`, `send`) before clicking,
   and re-verifies target/window identity at approval time so drift cancels the click cleanly.
2. `format_hud_telemetry_pill`: formats a compact live HUD status string showing Zero-Cloud %,
   median route latency (ms), estimated session $ saved, and active Window-Only pin state.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional

from distr.core.safety.window_only_pin import WindowPin


@dataclass(frozen=True)
class GhostConfirmationCard:
    request_id: str
    target_label: str
    cost_category: str
    x: int
    y: int
    width: int
    height: int
    window_owner: str
    prompt_text: str
    approve_hint: str = "Enter = Allow once"
    cancel_hint: str = "Esc = Cancel"


class GhostLockOnPreview:
    """Manages on-screen Ghost Target Lock-On confirmation cards with approval-time drift checks."""

    def __init__(
        self,
        *,
        show_overlay_fn: Optional[Callable[[GhostConfirmationCard], None]] = None,
        clear_overlay_fn: Optional[Callable[[str], None]] = None,
    ) -> None:
        self._show = show_overlay_fn
        self._clear = clear_overlay_fn
        self._active: Optional[GhostConfirmationCard] = None

    @property
    def active_card(self) -> Optional[GhostConfirmationCard]:
        return self._active

    def present(
        self,
        *,
        request_id: str,
        target_label: str,
        cost_category: str,
        x: int,
        y: int,
        width: int = 88,
        height: int = 36,
        window_owner: str = "",
    ) -> GhostConfirmationCard:
        cat = str(cost_category or "confirm").strip().upper()
        card = GhostConfirmationCard(
            request_id=request_id,
            target_label=target_label,
            cost_category=cat,
            x=int(x),
            y=int(y),
            width=max(24, int(width)),
            height=max(20, int(height)),
            window_owner=str(window_owner or ""),
            prompt_text=f"[{cat}] Click '{target_label}'?",
        )
        self._active = card
        if self._show is not None:
            self._show(card)
        return card

    def resolve(
        self,
        request_id: str,
        *,
        approved: bool,
        current_window_owner: str = "",
        target_still_unique: bool = True,
    ) -> tuple[bool, str]:
        """Resolve an active Ghost Lock-On card, failing closed if the target or window drifted."""
        card = self._active
        self._active = None
        if self._clear is not None:
            self._clear(request_id)
        if card is None or card.request_id != request_id:
            return False, "stale_confirmation_request"
        if not approved:
            return False, "user_declined"
        if card.window_owner and current_window_owner and current_window_owner != card.window_owner:
            return False, f"window_changed_during_approval:{card.window_owner}->{current_window_owner}"
        if not target_still_unique:
            return False, "target_drifted_or_ambiguous_during_approval"
        return True, "approved_once"


def format_hud_telemetry_pill(
    router_telemetry: Mapping[str, Any],
    *,
    window_pin: Optional[WindowPin] = None,
) -> str:
    """Format a compact, human-readable BaseJump Live HUD status pill."""
    pct = float(router_telemetry.get("zero_cloud_pct") or 0.0)
    med_ms = float(router_telemetry.get("median_route_ms") or 0.0)
    saved = float(router_telemetry.get("estimated_saved_usd") or 0.0)
    parts = [
        f"Local {pct:.0f}%",
        f"{med_ms:.1f}ms",
        f"Saved ${saved:.2f}",
    ]
    if window_pin is not None:
        parts.append(f"Pinned #{window_pin.window_id}")
    return " | ".join(parts)
