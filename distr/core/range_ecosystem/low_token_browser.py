"""Phase 5.2 — Low-Token Accessibility-Tree Browser & Research Router.

Routes web navigation and internet research to the lowest-token backend:
- ``agent_reach`` for structured platforms (YouTube, Reddit, X, GitHub, RSS, LinkedIn)
- ``a11y_snapshot`` (playwright-cli / DOM accessibility tree) for routine web UI interaction
- ``visual_screenshot`` ONLY when visual/layout/CSS/color inspection is explicitly required.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse

AGENT_REACH_HOSTS = frozenset({
    "github.com",
    "www.github.com",
    "youtube.com",
    "www.youtube.com",
    "youtu.be",
    "reddit.com",
    "www.reddit.com",
    "old.reddit.com",
    "x.com",
    "twitter.com",
    "linkedin.com",
    "www.linkedin.com",
    "news.ycombinator.com",
})

VISUAL_INTENT_RE = re.compile(
    r"\b(screenshot|visual|layout|align|alignment|color|colour|contrast|overlap|clipping|css|pixel|render|mockup|design review)\b",
    re.IGNORECASE,
)


@dataclass
class BrowserRouteDecision:
    backend: str  # "agent_reach" | "a11y_snapshot" | "visual_screenshot"
    reason: str
    estimated_tokens: int
    screenshot_baseline_tokens: int
    savings_ratio: float


def estimate_token_savings(dom_nodes: int = 80, screenshot_count: int = 1) -> dict[str, float | int]:
    """Compare compact accessibility-tree snapshot cost against full PNG screenshot loops."""
    a11y_tokens = max(120, int(dom_nodes) * 3)
    screenshot_tokens = max(1, int(screenshot_count)) * 2200
    ratio = round(a11y_tokens / float(screenshot_tokens), 4)
    return {
        "a11y_tokens": a11y_tokens,
        "screenshot_tokens": screenshot_tokens,
        "cost_fraction": ratio,
        "savings_pct": round((1.0 - ratio) * 100.0, 1),
    }


def choose_browser_strategy(task: str, url: str = "", *, dom_nodes: int = 80) -> BrowserRouteDecision:
    """Select the cheapest accurate browser/research backend for a task."""
    est = estimate_token_savings(dom_nodes=dom_nodes, screenshot_count=1)
    host = (urlparse(url).hostname or "").strip().lower() if url else ""

    if VISUAL_INTENT_RE.search(task or ""):
        return BrowserRouteDecision(
            backend="visual_screenshot",
            reason="Task explicitly requires visual/layout/color inspection",
            estimated_tokens=int(est["screenshot_tokens"]),
            screenshot_baseline_tokens=int(est["screenshot_tokens"]),
            savings_ratio=0.0,
        )

    if host in AGENT_REACH_HOSTS:
        return BrowserRouteDecision(
            backend="agent_reach",
            reason=f"Host {host} is served directly by Agent Reach structured extractors",
            estimated_tokens=180,
            screenshot_baseline_tokens=int(est["screenshot_tokens"]),
            savings_ratio=round(1.0 - (180 / float(est["screenshot_tokens"])), 4),
        )

    return BrowserRouteDecision(
        backend="a11y_snapshot",
        reason="Routine web navigation/form/data task routed to accessibility-tree snapshot",
        estimated_tokens=int(est["a11y_tokens"]),
        screenshot_baseline_tokens=int(est["screenshot_tokens"]),
        savings_ratio=round(1.0 - float(est["cost_fraction"]), 4),
    )
