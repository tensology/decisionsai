"""Phase 5 — RANGE Axis (Part B): Universal Desktop, Low-Token Browser, Signed Packs & Cross-Harness Memory."""

from .cross_harness_memory import CrossHarnessMemoryBridge, redact_secrets
from .human_takeover import DesktopActionGate, HumanTakeoverGuard, classify_desktop_action
from .low_token_browser import BrowserRouteDecision, choose_browser_strategy, estimate_token_savings
from .pack_marketplace import PackVerificationError, install_verified_pack, marketplace_status

__all__ = [
    "BrowserRouteDecision",
    "CrossHarnessMemoryBridge",
    "DesktopActionGate",
    "HumanTakeoverGuard",
    "PackVerificationError",
    "choose_browser_strategy",
    "classify_desktop_action",
    "estimate_token_savings",
    "install_verified_pack",
    "marketplace_status",
    "redact_secrets",
]
