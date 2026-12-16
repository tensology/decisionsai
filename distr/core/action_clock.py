"""Monotonic session clock and the six per-action latency clocks.

Adapted from Freefall's `clock.py` (MIT):
Tracks per-action millisecond splits across:
- `observation`: frame captured -> model request sent
- `transport`: request sent -> response headers received
- `inference`: response headers -> first token of this command's line
- `line`: first token of line -> newline complete
- `dispatch`: line complete -> OS event posted (includes safety gate)
- `app_response`: OS event posted -> first changed screen frame
- `feedback`: changed screen frame -> next planner turn
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
import time

CLOCK_NAMES: tuple[str, ...] = (
    "observation",
    "transport",
    "inference",
    "dispatch",
    "app_response",
    "feedback",
)


class SessionClock:
    def __init__(self) -> None:
        self.t0_mono = time.monotonic()
        self.t0_wall = time.time()

    def now(self) -> float:
        return time.monotonic() - self.t0_mono

    def from_mono(self, mono: float) -> float:
        return mono - self.t0_mono


def _ms(a: float | None, b: float | None) -> float | None:
    if a is None or b is None:
        return None
    return round((b - a) * 1000.0, 1)


@dataclass
class ActionTiming:
    turn: int
    index: int
    command: str
    frame_t: float | None = None
    request_t: float | None = None
    headers_t: float | None = None
    line_start_t: float | None = None
    line_done_t: float | None = None
    dispatched_t: float | None = None
    app_response_t: float | None = None
    feedback_t: float | None = None
    extra: dict[str, object] = field(default_factory=dict)

    def clocks(self) -> dict[str, float | None]:
        headers = self.headers_t if self.headers_t is not None else self.request_t
        return {
            "observation": _ms(self.frame_t, self.request_t),
            "transport": _ms(self.request_t, self.headers_t),
            "inference": _ms(headers, self.line_start_t),
            "line": _ms(self.line_start_t, self.line_done_t),
            "dispatch": _ms(self.line_done_t, self.dispatched_t),
            "app_response": _ms(self.dispatched_t, self.app_response_t),
            "feedback": _ms(self.app_response_t, self.feedback_t),
            "total": _ms(self.frame_t, self.dispatched_t),
        }

    def format_compact(self) -> str:
        c = self.clocks()
        labels = (
            ("observation", "obs"),
            ("transport", "net"),
            ("inference", "inf"),
            ("line", "line"),
            ("dispatch", "disp"),
            ("app_response", "app"),
            ("feedback", "fb"),
            ("total", "total"),
        )
        parts = [f"{short}={'-' if c[k] is None else f'{c[k]:.0f}'}" for k, short in labels]
        return " ".join(parts) + " ms"

    def to_dict(self) -> dict[str, object]:
        out = asdict(self)
        out["clocks"] = self.clocks()
        return out
