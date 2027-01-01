"""Editable USD pricing estimates for the cost ledger.

Not billing-grade invoices — static rates for operator visibility.
Edit constants below; do not hard-code rates elsewhere.
"""

from __future__ import annotations

import os
from typing import Any

# ---------------------------------------------------------------------------
# Provider token rates — USD per 1_000_000 input / output tokens
# ---------------------------------------------------------------------------
# Rough mid-tier list prices as of late 2025 / early 2026. Swap freely.
PROVIDER_RATES_USD_PER_1M: dict[str, dict[str, float]] = {
    "openai": {"input": 2.50, "output": 10.00},
    "anthropic": {"input": 3.00, "output": 15.00},
    "claude_code": {"input": 3.00, "output": 15.00},
    "gemini": {"input": 0.30, "output": 2.50},
    "antigravity": {"input": 0.30, "output": 2.50},
    "groq": {"input": 0.35, "output": 0.75},
    "deepseek": {"input": 0.28, "output": 0.42},
    "nvidia": {"input": 0.40, "output": 1.20},
    "kilocode": {"input": 3.00, "output": 12.00},
    "warp": {"input": 3.00, "output": 12.00},
    "cursor": {"input": 5.00, "output": 15.00},
    "codex": {"input": 5.00, "output": 15.00},
    "openrouter": {"input": 3.00, "output": 10.00},
    # Local / free — provider cost is always 0; resource estimate is separate.
    "ollama": {"input": 0.0, "output": 0.0},
    "local": {"input": 0.0, "output": 0.0},
    "pi-local": {"input": 0.0, "output": 0.0},
    "pi": {"input": 0.0, "output": 0.0},
}

LOCAL_PROVIDERS = frozenset({"ollama", "local", "pi-local", "pi", ""})

# ---------------------------------------------------------------------------
# Live Duplex S2S Socket Rates — USD per minute (socket-time billing)
# ---------------------------------------------------------------------------
LIVE_SOCKET_AUDIO_ONLY_USD_PER_MIN = 0.090       # $0.00150 / second
LIVE_SOCKET_VIDEO_1FPS_USD_PER_MIN = 0.105       # $0.00175 / second (+$0.00025/s for 1fps video)
IMAGE_TOKENS_1920PX_ESTIMATE = 1290

# ---------------------------------------------------------------------------
# Local resource estimate (electricity + RAM opportunity)
# Assumptions (documented; easy to edit):
# - LOCAL_RAM_GB_HOUR_USD: opportunity / cloud-equivalent RAM cost per GB-hour
# - LOCAL_KWH_USD: electricity rate (South Africa residential-ish default)
# - LOCAL_MODEL_WATTS: sustained draw for a 27B/30B-class local LLM on GPU/CPU
#   (ballpark; Mac Studio / desktop GPU idle+infer mix)
# - LOCAL_ASSUMED_RAM_GB: working set attributed to the local model process
# ---------------------------------------------------------------------------
LOCAL_RAM_GB_HOUR_USD = 0.01
LOCAL_KWH_USD = 0.15
LOCAL_ASSUMED_RAM_GB = 24.0
LOCAL_MODEL_WATTS = {
    "27b": 150.0,
    "30b": 180.0,
    "default": 140.0,
}


def normalize_provider(provider: str | None) -> str:
    return str(provider or "").strip().lower()


def is_local_provider(provider: str | None) -> bool:
    p = normalize_provider(provider)
    if p in LOCAL_PROVIDERS:
        return True
    return p.startswith("ollama") or p.startswith("local") or "pi-local" in p


def _vendor_from_routed_model(model: str | None) -> str:
    m = str(model or "").strip().lower()
    if not m:
        return ""
    if m.startswith("google/gemini") or m.startswith("gemini"):
        return "gemini"
    for vendor in ("deepseek", "anthropic", "openai", "groq", "nvidia", "ollama"):
        if m.startswith(f"{vendor}/") or f"/{vendor}-" in m or m.startswith(f"{vendor}-"):
            return vendor
    return ""


def rates_for(provider: str | None, *, model: str | None = None) -> dict[str, float]:
    p = normalize_provider(provider)
    if model and p in ("openrouter", "kilocode"):
        routed_vendor = _vendor_from_routed_model(model)
        if routed_vendor and routed_vendor in PROVIDER_RATES_USD_PER_1M:
            return dict(PROVIDER_RATES_USD_PER_1M[routed_vendor])
    if p in PROVIDER_RATES_USD_PER_1M:
        return dict(PROVIDER_RATES_USD_PER_1M[p])
    # Fuzzy aliases
    for key, rates in PROVIDER_RATES_USD_PER_1M.items():
        if key and key in p:
            return dict(rates)
    if is_local_provider(p):
        return {"input": 0.0, "output": 0.0}
    # Unknown cloud — use openrouter-ish middle ground rather than inventing 0.
    return dict(PROVIDER_RATES_USD_PER_1M["openrouter"])


def estimate_live_socket_cost_usd(
    socket_seconds: float | None,
    *,
    with_video: bool = True,
    include_video: bool | None = None,
    provider: str | None = "gemini",
) -> float:
    """Estimate live duplex WebSocket open-time USD from open seconds."""
    if is_local_provider(provider):
        return 0.0
    sec = max(0.0, float(socket_seconds or 0.0))
    if sec <= 0.0:
        return 0.0
    use_video = with_video if include_video is None else bool(include_video)
    rate_per_min = (
        LIVE_SOCKET_VIDEO_1FPS_USD_PER_MIN
        if use_video
        else LIVE_SOCKET_AUDIO_ONLY_USD_PER_MIN
    )
    return round((sec / 60.0) * float(rate_per_min), 8)


def estimate_provider_cost_usd(
    *,
    provider: str | None,
    model: str | None = None,
    tokens_in: int | None = None,
    tokens_out: int | None = None,
    tokens_total: int | None = None,
    cache_read_tokens: int | None = None,
    cache_write_tokens: int | None = None,
    cache_write_ttl: str | None = None,
    socket_seconds: float | None = None,
    socket_with_video: bool = True,
    provider_reported_cost_usd: float | None = None,
) -> float:
    """Estimate provider USD from token counts + live socket seconds (or exact provider-reported USD)."""
    if is_local_provider(provider):
        return 0.0
    sock_cost = estimate_live_socket_cost_usd(
        socket_seconds,
        with_video=socket_with_video,
        provider=provider,
    )
    if provider_reported_cost_usd is not None:
        return round(max(0.0, float(provider_reported_cost_usd)) + sock_cost, 8)
    rates = rates_for(provider, model=model)
    tin = max(0, int(tokens_in or 0))
    tout = max(0, int(tokens_out or 0))
    cread = max(0, int(cache_read_tokens or 0))
    cwrite = max(0, int(cache_write_tokens or 0))
    if tin == 0 and tout == 0 and tokens_total:
        # Split unknown total 40/60 in/out when providers only report one number.
        total = max(0, int(tokens_total))
        tin = int(total * 0.4)
        tout = total - tin
    # When provider prompt_tokens includes cache_read_tokens, charge non-cached input at full rate
    uncached_in = max(0, tin - cread) if cread > 0 and tin >= cread else tin
    in_rate = float(rates["input"])
    out_rate = float(rates["output"])
    norm_prov = normalize_provider(provider)
    ttl = (cache_write_ttl or "").strip().lower()
    if not ttl and norm_prov in {"anthropic", "claude_code"}:
        ttl = (os.environ.get("DECISIONSAI_ANTHROPIC_CACHE_TTL") or "1h").strip().lower()
    cache_write_mult = 2.0 if ttl == "1h" else 1.25
    cost = (
        (uncached_in / 1_000_000.0) * in_rate
        + (tout / 1_000_000.0) * out_rate
        + (cread / 1_000_000.0) * (in_rate * 0.1)
        + (cwrite / 1_000_000.0) * (in_rate * cache_write_mult)
        + sock_cost
    )
    return round(max(0.0, cost), 8)


def _watts_for_model(model: str | None) -> float:
    text = str(model or "").strip().lower()
    if "30b" in text or "32b" in text:
        return float(LOCAL_MODEL_WATTS["30b"])
    if "27b" in text or "22b" in text or "20b" in text:
        return float(LOCAL_MODEL_WATTS["27b"])
    return float(LOCAL_MODEL_WATTS["default"])


def estimate_local_resource_cost_usd(
    *,
    duration_seconds: float | None,
    model: str | None = None,
    ram_gb: float | None = None,
) -> tuple[float, str]:
    """Return (resource_cost_usd, notes) for local/ollama runs.

    Cost = electricity (kWh * rate) + RAM GB-hour * rate.
    """
    seconds = max(0.0, float(duration_seconds or 0.0))
    if seconds <= 0:
        return 0.0, "no duration; resource cost = 0"
    hours = seconds / 3600.0
    watts = _watts_for_model(model)
    kwh = (watts / 1000.0) * hours
    elec = kwh * float(LOCAL_KWH_USD)
    ram = float(ram_gb if ram_gb is not None else LOCAL_ASSUMED_RAM_GB)
    ram_cost = ram * hours * float(LOCAL_RAM_GB_HOUR_USD)
    total = round(elec + ram_cost, 8)
    notes = (
        f"local estimate: {seconds:.1f}s, {watts:.0f}W, {ram:.1f}GB RAM; "
        f"elec=${elec:.6f} ({kwh:.6f} kWh @ ${LOCAL_KWH_USD}/kWh) + "
        f"ram=${ram_cost:.6f} (@ ${LOCAL_RAM_GB_HOUR_USD}/GB-h). "
        f"Not a utility invoice."
    )
    return total, notes


def blended_cost_usd(provider_cost: float, resource_cost: float) -> float:
    return round(float(provider_cost or 0.0) + float(resource_cost or 0.0), 8)


def pricing_snapshot() -> dict[str, Any]:
    """Operator-visible copy of rates/assumptions."""
    return {
        "provider_rates_usd_per_1m": dict(PROVIDER_RATES_USD_PER_1M),
        "live_socket_audio_only_usd_per_min": LIVE_SOCKET_AUDIO_ONLY_USD_PER_MIN,
        "live_socket_video_1fps_usd_per_min": LIVE_SOCKET_VIDEO_1FPS_USD_PER_MIN,
        "local_ram_gb_hour_usd": LOCAL_RAM_GB_HOUR_USD,
        "local_kwh_usd": LOCAL_KWH_USD,
        "local_assumed_ram_gb": LOCAL_ASSUMED_RAM_GB,
        "local_model_watts": dict(LOCAL_MODEL_WATTS),
        "note": "Static estimates (overridden by provider_reported_cost_usd when returned inline). Edit pricing.py to change.",
    }
