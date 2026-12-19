"""Streaming line-by-line desktop command parser, coordinate scaling, and execution modes.

Adapted from Freefall's `commands.py` and `brain/loop.py` (MIT).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Any, Literal

from distr.core.instant_commands import MODIFIER_ORDER, parse_combo

ExecutionMode = Literal["dry-run", "background", "drive", "guide"]
EXECUTION_MODES: tuple[ExecutionMode, ...] = ("dry-run", "background", "drive", "guide")

GUIDE_VERBS: frozenset[str] = frozenset(
    {"point", "circle", "arrow", "highlight", "clear", "inspect", "say", "done", "wait"}
)
MUTATING_VERBS: frozenset[str] = frozenset(
    {
        "click",
        "double",
        "drag",
        "scroll",
        "type",
        "press",
        "hold",
        "release",
        "open",
        "el_press",
        "el_type",
        "el_focus",
    }
)
MODIFIER_KEYS: frozenset[str] = frozenset(MODIFIER_ORDER)

GLOBAL_COMBOS: dict[str, list[set[str]]] = {
    "macos": [
        {"cmd", "space"},
        {"cmd", "option", "space"},
        {"cmd", "tab"},
        {"cmd", "shift", "tab"},
    ],
    "windows": [
        {"cmd"},
        {"cmd", "s"},
        {"cmd", "r"},
        {"cmd", "tab"},
        {"control", "escape"},
        {"option", "tab"},
        {"option", "shift", "tab"},
    ],
    "linux": [
        {"cmd"},
        {"cmd", "space"},
        {"cmd", "tab"},
        {"option", "tab"},
        {"option", "shift", "tab"},
        {"option", "f2"},
    ],
}


class RejectedCommand(ValueError):
    """Raised when a streamed line violates the command grammar."""


@dataclass(frozen=True)
class Command:
    verb: str
    args: dict[str, Any] = field(default_factory=dict)
    raw: str = ""

    @property
    def element_id(self) -> int | None:
        val = self.args.get("element")
        return val if isinstance(val, int) else None


def _unquote(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        inner = s[1:-1]
        out: list[str] = []
        i = 0
        while i < len(inner):
            ch = inner[i]
            if ch == "\\" and i + 1 < len(inner):
                nxt = inner[i + 1]
                if nxt == "n":
                    out.append("\n")
                elif nxt == "r":
                    out.append("\r")
                elif nxt == "t":
                    out.append("\t")
                else:
                    out.append(nxt)
                i += 2
            else:
                out.append(ch)
                i += 1
        return "".join(out)
    raise RejectedCommand(f"Expected double-quoted string, got {raw!r}")


def model_coordinate_space(model: str) -> str:
    """Return 'norm1000' or 'pixels' by model id (Freefall 0.3.0: Qwen3-VL, Qwen3.5, Holo3, Gemini)."""
    low = (model or "").strip().lower()
    name = low.rsplit("/", 1)[-1]
    if re.match(r"(?:qwen3-vl|qwen3\.5|holo-?3(?:\.\d+)?)(?:$|[:-])", name):
        return "norm1000"
    return "norm1000" if "gemini" in low else "pixels"


def _scale_xy(x: int, y: int, *, space: str, width: int, height: int) -> tuple[int, int]:
    if space == "norm1000" and width > 0 and height > 0:
        if not (0 <= x <= 1000 and 0 <= y <= 1000):
            raise RejectedCommand(f"norm1000 coordinates out of 0..1000 bounds: ({x}, {y})")
        return round(x * width / 1000), round(y * height / 1000)
    return x, y


def parse_command_line(
    line: str,
    *,
    coordinate_space: str = "pixels",
    frame_width: int = 1440,
    frame_height: int = 900,
) -> Command | None:
    """Parse one complete command line; ignore blank/comment lines; raise `RejectedCommand` on malformed syntax."""
    stripped = (line or "").strip()
    if not stripped or stripped.startswith("#"):
        return None
    # Strip optional markdown fence noise
    if stripped.startswith("```"):
        return None

    parts = stripped.split(None, 1)
    verb = parts[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""

    # Accessibility element targeting: `press #12`, `focus #3`, `type #7 "hello"`, `point #4 "Search"`
    if verb in ("press", "focus") and rest.startswith("#") and rest[1:].isdigit():
        el_id = int(rest[1:])
        if el_id < 1:
            raise RejectedCommand("Element id must be >= 1")
        return Command("el_press" if verb == "press" else "el_focus", {"element": el_id}, raw=stripped)

    if verb == "type" and rest.startswith("#"):
        m = re.match(r"^#(\d+)\s+(.+)$", rest, re.S)
        if not m:
            raise RejectedCommand(f"Invalid element type syntax: {stripped!r}")
        el_id = int(m.group(1))
        if el_id < 1:
            raise RejectedCommand("Element id must be >= 1")
        return Command("el_type", {"element": el_id, "text": _unquote(m.group(2))}, raw=stripped)

    if verb == "point":
        if rest.startswith("#"):
            m = re.match(r"^#(\d+)(?:\s+(.+))?$", rest)
            if not m:
                raise RejectedCommand(f"Invalid element point syntax: {stripped!r}")
            label = _unquote(m.group(2)) if m.group(2) else ""
            return Command("point", {"element": int(m.group(1)), "label": label}, raw=stripped)
        if rest.startswith('"'):
            return Command("point", {"instruction": _unquote(rest)}, raw=stripped)
        m = re.match(r"^(-?\d+)\s+(-?\d+)(?:\s+(.+))?$", rest)
        if not m:
            raise RejectedCommand(f"Invalid point coordinates: {stripped!r}")
        px, py = _scale_xy(
            int(m.group(1)),
            int(m.group(2)),
            space=coordinate_space,
            width=frame_width,
            height=frame_height,
        )
        label = _unquote(m.group(3)) if m.group(3) else ""
        return Command("point", {"x": px, "y": py, "label": label}, raw=stripped)

    if verb in ("move", "double"):
        tokens = rest.split()
        if len(tokens) != 2 or not all(t.lstrip("-").isdigit() for t in tokens):
            raise RejectedCommand(f"Invalid {verb} coordinates: {stripped!r}")
        px, py = _scale_xy(
            int(tokens[0]),
            int(tokens[1]),
            space=coordinate_space,
            width=frame_width,
            height=frame_height,
        )
        return Command(verb, {"x": px, "y": py}, raw=stripped)

    if verb == "click":
        tokens = rest.split()
        if len(tokens) < 2 or not (tokens[0].lstrip("-").isdigit() and tokens[1].lstrip("-").isdigit()):
            raise RejectedCommand(f"Invalid click coordinates: {stripped!r}")
        px, py = _scale_xy(
            int(tokens[0]),
            int(tokens[1]),
            space=coordinate_space,
            width=frame_width,
            height=frame_height,
        )
        button = "left"
        count = 1
        for tok in tokens[2:]:
            low_tok = tok.lower()
            if low_tok in ("left", "right", "middle"):
                button = low_tok
            elif low_tok.startswith("x") and low_tok[1:].isdigit():
                count = max(1, min(3, int(low_tok[1:])))
            else:
                raise RejectedCommand(f"Unknown click modifier {tok!r}")
        return Command("click", {"x": px, "y": py, "button": button, "count": count}, raw=stripped)

    if verb in ("drag", "arrow"):
        tokens = rest.split()
        if len(tokens) != 4 or not all(t.lstrip("-").isdigit() for t in tokens):
            raise RejectedCommand(f"Invalid {verb} coordinates: {stripped!r}")
        x1, y1 = _scale_xy(
            int(tokens[0]), int(tokens[1]), space=coordinate_space, width=frame_width, height=frame_height
        )
        x2, y2 = _scale_xy(
            int(tokens[2]), int(tokens[3]), space=coordinate_space, width=frame_width, height=frame_height
        )
        if verb == "arrow" and (x1, y1) == (x2, y2):
            raise RejectedCommand("Zero-length arrow rejected")
        return Command(verb, {"x1": x1, "y1": y1, "x2": x2, "y2": y2}, raw=stripped)

    if verb == "scroll":
        tokens = rest.split()
        if len(tokens) != 4 or not all(t.lstrip("-").isdigit() for t in tokens):
            raise RejectedCommand(f"Invalid scroll arguments: {stripped!r}")
        px, py = _scale_xy(
            int(tokens[0]), int(tokens[1]), space=coordinate_space, width=frame_width, height=frame_height
        )
        return Command("scroll", {"x": px, "y": py, "dx": int(tokens[2]), "dy": int(tokens[3])}, raw=stripped)

    if verb in ("inspect", "highlight"):
        tokens = rest.split()
        if len(tokens) != 4 or not all(t.lstrip("-").isdigit() for t in tokens):
            raise RejectedCommand(f"Invalid {verb} box: {stripped!r}")
        px, py = _scale_xy(
            int(tokens[0]), int(tokens[1]), space=coordinate_space, width=frame_width, height=frame_height
        )
        pw, ph = _scale_xy(
            int(tokens[2]), int(tokens[3]), space=coordinate_space, width=frame_width, height=frame_height
        )
        return Command(verb, {"x": px, "y": py, "w": max(1, pw), "h": max(1, ph)}, raw=stripped)

    if verb == "circle":
        tokens = rest.split()
        if len(tokens) != 3 or not all(t.lstrip("-").isdigit() for t in tokens):
            raise RejectedCommand(f"Invalid circle arguments: {stripped!r}")
        px, py = _scale_xy(
            int(tokens[0]), int(tokens[1]), space=coordinate_space, width=frame_width, height=frame_height
        )
        return Command("circle", {"x": px, "y": py, "r": max(1, int(tokens[2]))}, raw=stripped)

    if verb == "clear":
        return Command("clear", {}, raw=stripped)

    if verb in ("type", "say", "done", "open"):
        return Command(verb, {"text": _unquote(rest) if rest else ""}, raw=stripped)

    if verb == "press":
        keys = parse_combo(rest)
        if not keys:
            raise RejectedCommand(f"Invalid key chord: {rest!r}")
        return Command("press", {"keys": keys}, raw=stripped)

    if verb in ("hold", "release"):
        low_rest = rest.lower()
        if low_rest.startswith("mouse"):
            toks = low_rest.split()
            btn = toks[1] if len(toks) > 1 and toks[1] in ("left", "right", "middle") else "left"
            return Command(verb, {"mouse": btn}, raw=stripped)
        if low_rest == "all" and verb == "release":
            return Command("release", {"key": "all"}, raw=stripped)
        keys = parse_combo(low_rest)
        if not keys or len(keys) != 1:
            raise RejectedCommand(f"Invalid {verb} key: {rest!r}")
        return Command(verb, {"key": keys[0]}, raw=stripped)

    if verb == "wait":
        if not rest.isdigit():
            raise RejectedCommand(f"Invalid wait ms: {rest!r}")
        return Command("wait", {"ms": min(10_000, max(0, int(rest)))}, raw=stripped)

    raise RejectedCommand(f"Unknown command verb: {verb!r}")


def moves_focus(cmd: Command) -> bool:
    """True when `cmd` may shift keyboard focus, invalidating stale focus reports for Return/Space."""
    v = cmd.verb
    if v in ("el_focus", "el_type", "el_press", "click", "double", "drag", "open", "type"):
        return True
    if v in ("hold", "release"):
        key = cmd.args.get("key")
        return key == "all" or (key is not None and key not in MODIFIER_KEYS)
    if v == "press":
        return not (set(cmd.args.get("keys") or ()) <= MODIFIER_KEYS)
    return False


class LineParser:
    """Incremental line splitter that emits complete `Command` objects as tokens stream in."""

    def __init__(
        self,
        *,
        coordinate_space: str = "pixels",
        frame_width: int = 1440,
        frame_height: int = 900,
    ) -> None:
        self.coordinate_space = coordinate_space
        self.frame_width = frame_width
        self.frame_height = frame_height
        self._buf = ""

    def feed(self, delta: str) -> list[Command]:
        if not delta:
            return []
        self._buf += delta
        commands: list[Command] = []
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            cmd = parse_command_line(
                line,
                coordinate_space=self.coordinate_space,
                frame_width=self.frame_width,
                frame_height=self.frame_height,
            )
            if cmd is not None:
                commands.append(cmd)
        return commands

    def finish(self) -> list[Command]:
        rem = self._buf
        self._buf = ""
        if not rem.strip():
            return []
        cmd = parse_command_line(
            rem,
            coordinate_space=self.coordinate_space,
            frame_width=self.frame_width,
            frame_height=self.frame_height,
        )
        return [cmd] if cmd is not None else []
