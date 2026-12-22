"""Sub-millisecond deterministic desktop & browser command matcher (pre-LLM).

Adapted from Freefall's `instant.py`, `act/keys.py`, and `open_links.py` (MIT):
- Matches common single-step desktop actions (`scroll up/down`, `page down`,
  `half a page`, `next/previous tab`, `zoom in/out`, `click / double / right`,
  `press <chord>`, `type <literal>`, `open <App|Folder|URL>`, and contextual
  `again` / `a little more` / `another page` within 15 seconds) in <1 ms with
  zero model or network call.
- Enforces `BROWSER_ONLY` for `find`, `back`, `forward`, `reload`, and
  `new_tab` so `Cmd+R` / `Cmd+[` / `Cmd+T` never misfire inside code editors
  or mail clients.
- Rejects compound or task-like requests (`_TASKY`, e.g. "open Safari and
  search for X", "type a reply to Anna") so those pass straight to the LLM.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import re
import sys
import threading
import time
import unicodedata
from urllib.parse import parse_qsl, urlsplit

REPEAT_WINDOW_S = 30.0
NOTCH_PX = 120
DEFAULT_NOTCHES = 3
MAX_NOTCHES = 30
MAX_OPEN_CHARS = 60
MAX_LINK_CHARS = 512
MAX_TYPE_CHARS = 400
PAGE_FRACTION = 0.85
MAX_PAGES = 10

MODIFIER_ORDER = ("control", "option", "shift", "cmd", "fn")
KEY_ALIASES: dict[str, str] = {
    "command": "cmd",
    "meta": "cmd",
    "super": "cmd",
    "win": "cmd",
    "alt": "option",
    "opt": "option",
    "ctrl": "control",
    "ctl": "control",
    "enter": "return",
    "esc": "escape",
    "backspace": "delete",
    "del": "forwarddelete",
    "pgup": "pageup",
    "pgdn": "pagedown",
    "plus": "=",
    "minus": "-",
    "arrowup": "up",
    "arrowdown": "down",
    "arrowleft": "left",
    "arrowright": "right",
}
VALID_KEYS: frozenset[str] = frozenset(
    {
        *tuple("abcdefghijklmnopqrstuvwxyz0123456789"),
        "=",
        "+",
        "-",
        "]",
        "[",
        "'",
        ";",
        "\\",
        ",",
        "/",
        ".",
        "`",
        "return",
        "tab",
        "space",
        "delete",
        "escape",
        "forwarddelete",
        "home",
        "end",
        "pageup",
        "pagedown",
        "left",
        "right",
        "down",
        "up",
        "capslock",
        *(f"f{i}" for i in range(1, 13)),
        "volumeup",
        "volumedown",
        "mute",
        *MODIFIER_ORDER,
    }
)


def resolve_platform(platform: str | None = None) -> str:
    p = (platform or sys.platform).strip().lower()
    if p in ("darwin", "macos", "mac"):
        return "macos"
    if p.startswith("win"):
        return "windows"
    return "linux"


def quote_arg(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def parse_combo(raw: str) -> list[str] | None:
    """Validate and canonicalize a `+`-joined key chord (modifiers first, at most 1 non-modifier)."""
    parts = [p.strip().lower() for p in (raw or "").split("+") if p.strip()]
    if not parts or len(parts) > 5:
        return None
    mods: list[str] = []
    regular: list[str] = []
    for item in parts:
        canonical = KEY_ALIASES.get(item, item)
        if canonical == "+":
            canonical = "="
        if canonical not in VALID_KEYS:
            return None
        if canonical in MODIFIER_ORDER:
            if canonical not in mods:
                mods.append(canonical)
        else:
            regular.append(canonical)
    if len(regular) > 1:
        return None
    mods.sort(key=MODIFIER_ORDER.index)
    return [*mods, *regular]


_BARE_DOMAIN_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+(?:/[^\s]*)?$"
)
_FORBIDDEN_SCHEMES = frozenset({"javascript", "data", "file", "vbscript", "ssh", "telnet", "smb", "ftp"})


def link_error(target: str) -> str | None:
    """Return an error reason if `target` uses a forbidden URL scheme or unsafe mailto parameter."""
    if not target or any(ord(c) < 32 for c in target):
        return "invalid open target"
    if ":" in target and not target.startswith("/"):
        scheme = target.split(":", 1)[0].lower()
        if scheme in _FORBIDDEN_SCHEMES:
            return f"refusing unsafe URL scheme {scheme}:"
        if scheme == "mailto":
            parsed = urlsplit(target)
            for key, _val in parse_qsl(parsed.query, keep_blank_values=True):
                if key.lower() not in {"subject", "body"}:
                    return f"unsupported mailto parameter {key!r}"
            return None
        if scheme in {"https", "http"}:
            parsed = urlsplit(target)
            if not parsed.netloc:
                return "URL has no host"
            return None
    return None


def instant_link(raw: str) -> str | None:
    """Normalize an explicit `https://`, `mailto:`, or unambiguous bare domain."""
    candidate = (raw or "").strip()
    if not candidate or len(candidate) > MAX_LINK_CHARS or any(c.isspace() for c in candidate):
        return None
    lower = candidate.lower()
    if lower.startswith(("https://", "http://", "mailto:")):
        return None if link_error(candidate) else candidate
    if ":" in candidate:
        return None
    if _BARE_DOMAIN_RE.match(candidate):
        # Avoid treating ".app" bundle names like "DecisionsAI.app" as web domains
        host = candidate.split("/", 1)[0].lower()
        if host.endswith((".app", ".py", ".sh", ".md", ".txt", ".json", ".pdf", ".dmg")):
            return None
        return f"https://{candidate}"
    return None


_TASKY = re.compile(
    r"\b(and|then|in|into|on|onto|to|with|for|from|at|about|after|before|until|so|that|which|if)\b|[,;:!?]",
    re.I,
)
_ARTICLE = re.compile(r"^(a|an|the|my|some|this|that|new)\b", re.I)
_OPEN_NAME = re.compile(r"^[\w .'&+~/-]+$")
_POLITE = re.compile(
    r"^(?:(?:yeah|yes|sure|right|great|cool|nice|okay|ok|alright|all\s+right|um+|uh+|so|now|well|hey)[.,!\s]+|please[.,!\s]+|hey\s+(?:decisions|oracle|freefall|base\s*jump)[.,!\s]+|(?:decisions|oracle|freefall|base\s*jump)[.,!\s]+|(?:can|could|would)\s+you\s+|just\s+)+",
    re.I,
)
_PLEASE_SUFFIX = re.compile(r"\splease[.!?]*$", re.I)
_SCROLL = re.compile(
    r"^scroll\s+(up|down)(?:\s+(?:by\s+)?(\d{1,3})(?:\s+(?:times|notches|steps|lines))?|\s+((?:a\s+)?(?:little|tiny|wee)(?:\s+bit)?\s+more|a\s+bit\s+more|some\s+more|a\s+(?:little\s+)?bit|a\s+little|a\s+lot|more))?$",
    re.I,
)
_NUM = {"a": 1, "one": 1, "1": 1, "two": 2, "three": 3, "four": 4, "five": 5}
_PAGE_SCROLL = re.compile(
    r"^(?:scroll|go|move)\s+(up|down)\s+(?:by\s+)?"
    r"(?:(half)\s+(?:a\s+|of\s+a\s+)?|(a|one|two|three|four|five|\d{1,2})\s+(?:full\s+|whole\s+|entire\s+)?)"
    r"(?:page|screen)s?$",
    re.I,
)
_PAGE_KEY = re.compile(r"^page\s+(up|down)$", re.I)
_ANOTHER_PAGE = re.compile(
    r"^(?:another|one\s+more|next)\s+(?:full\s+)?(?:page|screen)$|^another(?:\s+one)?$",
    re.I,
)
_TAB = re.compile(r"^(?:(?:go|switch)\s+to\s+)?(?:the\s+)?(next|previous|prev)\s+tab$", re.I)
_ZOOM = re.compile(r"^zoom\s+(in|out)$", re.I)
_CLICK = re.compile(r"^(?:(double|right)[\s-]+)?click(?:\s+(?:here|there|it|that))?$", re.I)
_SHORTCUT_PHRASES = {
    "find": (
        r"find|find\s+(?:on|in)\s+(?:this\s+|the\s+)?page|(?:open|show)\s+(?:the\s+)?find(?:\s+bar)?"
        r"|search\s+(?:on\s+)?(?:this|the)\s+page"
        r"|abr[ea]\s+(?:la\s+)?barra\s+de\s+b[uú]squeda|buscar\s+en\s+(?:la|esta)\s+p[aá]gina"
    ),
    "back": r"(?:go\s+)?back|go\s+back\s+a\s+page|(?:ir\s+)?atr[aá]s|vuelve\s+atr[aá]s|volver(?:\s+atr[aá]s)?|regresar",
    "forward": r"go\s+forward|(?:ir\s+)?adelante|avanzar",
    "reload": (
        r"(?:reload|refresh)(?:\s+(?:the|this)\s+page)?"
        r"|(?:recarga|recargar|actualiza|actualizar)(?:\s+(?:la|esta)\s+p[aá]gina)?"
    ),
    "new_tab": r"(?:open\s+)?(?:a\s+)?new\s+tab|(?:abr[ea]\s+)?(?:una\s+)?nueva\s+pesta[nñ]a",
    "close_tab": r"close\s+(?:this\s+|the\s+)?tab",
    "scroll_top": r"(?:scroll|go)\s+to\s+(?:the\s+)?top(?:\s+of\s+(?:the\s+|this\s+)?page)?|top\s+of\s+(?:the\s+|this\s+)?page",
    "scroll_bottom": r"(?:scroll|go)\s+to\s+(?:the\s+)?bottom(?:\s+of\s+(?:the\s+|this\s+)?page)?|bottom\s+of\s+(?:the\s+|this\s+)?page",
    "undo": r"undo(?:\s+(?:that|it|this))?|deshac(?:er|e)(?:\s+eso)?",
    "next_item": r"(?:go\s+)?(?:to\s+)?(?:the\s+)?next\s+(?:image|photo|picture|pic|slide|one)(?:\s+again)?|go\s+next(?:\s+again)?",
    "prev_item": r"(?:go\s+)?(?:to\s+)?(?:the\s+)?(?:previous|prev)\s+(?:image|photo|picture|pic|slide|one)(?:\s+again)?|go\s+(?:previous|prev)(?:\s+again)?",
}
_SHORTCUT = re.compile(
    "^(?:" + "|".join(f"(?P<{name}>{rx})" for name, rx in _SHORTCUT_PHRASES.items()) + ")$",
    re.I,
)
BROWSER_ONLY = frozenset({"find", "back", "forward", "reload", "new_tab", "close_tab"})
_BROWSER_NAMES = frozenset(
    {
        "chrome",
        "msedge",
        "edge",
        "arc",
        "orion",
        "zen",
        "zen browser",
        "duckduckgo",
        "librewolf",
        "tor browser",
        "mullvad browser",
        "waterfox",
        "floorp",
        "vivaldi",
        "sigmaos",
        "dia",
        "comet",
        "thorium",
        "yandex",
        "whale",
        "naver whale",
        "epiphany",
        "gnome web",
        "konqueror",
    }
)
_BROWSER_FAMILY = re.compile(
    r"^(?:google\s+chrome|chromium|microsoft\s+edge|mozilla\s+firefox|firefox|safari|brave(?:\s+browser)?|opera)(?:\s.*)?$"
)
_REPEAT = re.compile(
    r"^(?:(again|do\s+(?:it|that)\s+again|scroll\s+again|once\s+more|one\s+more\s+time|keep\s+going|keep\s+scrolling|scroll\s+(?:some\s+)?more|more)"
    r"|((?:scroll\s+)?(?:a\s+)?(?:little|tiny|bit|wee)(?:\s+bit)?\s+more))$",
    re.I,
)


def is_browser(app: str | None) -> bool:
    """Return True when `app` is a known web browser."""
    if not isinstance(app, str):
        return False
    name = re.sub(r"\.exe$", "", app.strip().lower()).strip()
    return name in _BROWSER_NAMES or bool(_BROWSER_FAMILY.match(name))


def _shortcut_keys(name: str, platform: str | None) -> tuple[str, ...]:
    mac = resolve_platform(platform) == "macos"
    if name == "back":
        return ("cmd", "[") if mac else ("alt", "left")
    if name == "forward":
        return ("cmd", "]") if mac else ("alt", "right")
    if name == "scroll_top":
        return ("cmd", "up") if mac else ("control", "home")
    if name == "scroll_bottom":
        return ("cmd", "down") if mac else ("control", "end")
    if name == "next_item":
        return ("right",)
    if name == "prev_item":
        return ("left",)
    key = {"find": "f", "reload": "r", "new_tab": "t", "close_tab": "w", "undo": "z"}[name]
    return ("cmd" if mac else "control", key)


class InstantError(ValueError):
    """User-facing error when a matched instant command cannot execute on the current screen."""


@dataclass(frozen=True)
class Intent:
    kind: str  # open | scroll | press | click | type | repeat
    text: str = ""
    keys: tuple[str, ...] = ()
    dx: int = 0
    dy: int = 0
    button: str = "left"
    count: int = 1
    scale: float = 1.0
    pages: float = 0.0


def _quoted(s: str) -> str | None:
    s = s.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in "\"'":
        return s[1:-1]
    if len(s) >= 2 and s[0] == "\u201c" and s[-1] == "\u201d":
        return s[1:-1]
    return None


def _current_frontmost_app() -> str | None:
    try:
        from distr.core.desktop_awareness import get_cached_app_name

        return get_cached_app_name() or None
    except Exception:
        return None


def match_instant(
    text: str,
    *,
    last_scroll: tuple[float, int, int] | None = None,
    now: float | None = None,
    platform: str | None = None,
    app: str | None = None,
) -> Intent | None:
    """Match `text` to a zero-LLM `Intent` in <1 ms, or return None to let the LLM handle it."""
    if not isinstance(text, str) or "\n" in text.strip() or len(text) > MAX_TYPE_CHARS + 16:
        return None

    target_app = app if app is not None else _current_frontmost_app()
    request = _POLITE.sub("", text.strip())
    if please := _PLEASE_SUFFIX.search(request):
        request = request[: please.start()].rstrip().removesuffix(",")

    if match_open := re.fullmatch(r"open\s+(.+)", request, re.I):
        rest_open = match_open[1]
        quoted = _quoted(rest_open)
        if quoted is not None or not any(c.isspace() for c in rest_open):
            link = instant_link(quoted or rest_open)
            # Dictated URLs often end with a full stop ("Open Amazon.com.").
            # Retry unquoted bare hosts without a single trailing period.
            if (
                quoted is None
                and rest_open.endswith(".")
                and not any(c in rest_open for c in "/#?")
                and (link is None or not link.startswith("https://"))
            ):
                retry = instant_link(rest_open[:-1])
                if retry is not None and retry.startswith("https://"):
                    link = retry
            if link:
                return Intent("open", text=link)

    s = request.replace("\u2019", "'").rstrip(" .!?").strip()
    if not s:
        return None
    low = s.lower()
    verb_match = re.match(r"^(\S+)(?:\s+(.*))?$", s, re.S)
    if verb_match is None:
        return None
    verb = verb_match.group(1).lower()
    rest = (verb_match.group(2) or "").strip()

    if not any(q in s for q in "\"'\u201c\u201d\u2018\u00ab\u00bb"):
        m = _SHORTCUT.match(unicodedata.normalize("NFC", low).lstrip("\u00a1\u00bf").strip())
        if m and m.lastgroup:
            if m.lastgroup in BROWSER_ONLY and not is_browser(target_app):
                return None
            return Intent("press", keys=_shortcut_keys(m.lastgroup, platform))

    if verb == "type" and rest:
        q = _quoted(rest)
        if q is not None:
            body = q
        else:
            body = rest
            if _ARTICLE.match(body) or _TASKY.search(body):
                return None
        if not body or len(body) > MAX_TYPE_CHARS or "\n" in body or not body.isprintable():
            return None
        return Intent("type", text=body)

    if verb == "open" and rest:
        name = re.sub(r"^(the|my)\s+", "", rest, flags=re.I).strip()
        name = re.sub(r"\s(app|application)$", "", name, flags=re.I).strip()
        name = re.sub(r"\sfolder$", "", name, flags=re.I).strip()
        if (
            not name
            or len(name) > MAX_OPEN_CHARS
            or len(name.split()) > 4
            or not _OPEN_NAME.match(name)
            or _ARTICLE.match(name)
            or _TASKY.search(name)
            or name.lower() in {"tab", "window", "it", "this", "that", "up", "a new tab", "new tab"}
        ):
            return None
        return Intent("open", text=name)

    m = _SCROLL.match(low)
    if m:
        sign = 1 if m.group(1) == "down" else -1
        notches = DEFAULT_NOTCHES
        if m.group(2):
            notches = int(m.group(2))
            if not 1 <= notches <= MAX_NOTCHES:
                return None
        elif m.group(3):
            word = m.group(3)
            notches = 8 if "lot" in word else DEFAULT_NOTCHES if word == "more" else 1
        return Intent("scroll", dy=sign * notches * NOTCH_PX)

    m = _PAGE_SCROLL.match(low)
    if m:
        sign = 1 if m.group(1) == "down" else -1
        if m.group(2):
            return Intent("scroll", pages=sign * 0.5)
        n = _NUM.get(m.group(3).lower()) or int(m.group(3))
        if not 1 <= n <= MAX_PAGES:
            return None
        return Intent("scroll", pages=float(sign * n))

    m = _PAGE_KEY.match(low)
    if m:
        return Intent("scroll", pages=1.0 if m.group(1) == "down" else -1.0)

    if _ANOTHER_PAGE.match(low):
        if last_scroll is not None and now is not None:
            t_prev, dx_prev, dy_prev = last_scroll
            if 0 <= now - t_prev <= REPEAT_WINDOW_S and (dx_prev or dy_prev):
                return Intent("repeat", dx=dx_prev, dy=dy_prev)
        if low.startswith("another") and "page" not in low and "screen" not in low:
            return None
        return Intent("scroll", pages=1.0)

    m = _TAB.match(low)
    if m:
        keys = ("control", "tab") if m.group(1).lower() == "next" else ("control", "shift", "tab")
        return Intent("press", keys=keys)

    m = _ZOOM.match(low)
    if m:
        shortcut = "cmd" if resolve_platform(platform) == "macos" else "control"
        return Intent("press", keys=(shortcut, "=") if m.group(1).lower() == "in" else (shortcut, "-"))

    if verb == "press" and rest:
        chord = re.sub(r"^(the\s+)", "", rest, flags=re.I)
        chord = re.sub(r"\s(key|keys)$", "", chord, flags=re.I).strip()
        words = chord.replace("+", " ").split()
        if not words or len(words) > 5:
            return None
        keys_list = parse_combo("+".join(words))
        if keys_list is None:
            return None
        return Intent("press", keys=tuple(keys_list))

    m = _CLICK.match(low)
    if m:
        modifier = (m.group(1) or "").lower()
        if modifier == "double":
            return Intent("click", count=2)
        if modifier == "right":
            return Intent("click", button="right")
        return Intent("click")

    m = _REPEAT.match(low)
    if m and last_scroll is not None and now is not None:
        t_prev, dx_prev, dy_prev = last_scroll
        if 0 <= now - t_prev <= REPEAT_WINDOW_S and (dx_prev or dy_prev):
            return Intent("repeat", dx=dx_prev, dy=dy_prev, scale=0.5 if m.group(2) else 1.0)

    return None


def _scaled(v: int, k: float) -> int:
    if not v:
        return 0
    return int(math.copysign(max(40, round(abs(v) * k)), v))


def resolved_scroll_delta(intent: Intent, height: int) -> tuple[int, int]:
    """Compute effective `(dx, dy)` in pixels for `scroll` or `repeat` intents."""
    if intent.kind == "scroll":
        dy = intent.dy
        if intent.pages:
            dy = int(
                math.copysign(
                    max(NOTCH_PX, round(abs(intent.pages) * height * PAGE_FRACTION)),
                    intent.pages,
                )
            )
        return intent.dx, dy
    if intent.kind == "repeat":
        return _scaled(intent.dx, intent.scale), _scaled(intent.dy, intent.scale)
    return 0, 0


def plan_command_lines(
    intent: Intent,
    width: int = 1440,
    height: int = 900,
    pointer: tuple[int, int] | None = None,
) -> list[str]:
    """Convert a matched `Intent` into validated computer-use command lines."""
    if width <= 0 or height <= 0:
        raise InstantError("Invalid screen frame dimensions")
    if pointer is not None and not (0 <= pointer[0] < width and 0 <= pointer[1] < height):
        pointer = None
    x, y = pointer if pointer is not None else (width // 2, height // 2)
    k = intent.kind
    if k in ("scroll", "repeat"):
        dx, dy = resolved_scroll_delta(intent, height)
        return [f"scroll {x} {y} {dx} {dy}"]
    if k == "press":
        return ["press " + "+".join(intent.keys)]
    if k == "type":
        return ["type " + quote_arg(intent.text)]
    if k == "open":
        if err := link_error(intent.text):
            raise InstantError(err)
        if len(intent.text) > MAX_LINK_CHARS:
            raise InstantError(f"open target exceeds {MAX_LINK_CHARS} characters")
        return ["open " + quote_arg(intent.text)]
    if k == "click":
        if pointer is None:
            raise InstantError("Point at what to click before saying 'click'.")
        if intent.count == 2:
            return [f"double {x} {y}"]
        return [f"click {x} {y}" + (" right" if intent.button == "right" else "")]
    raise InstantError(f"Unknown instant command kind: {k!r}")


class InstantSessionTracker:
    """Thread-safe 15-second scroll memory enabling 'again' and 'a little more'."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._lock = threading.Lock()
        self._last_scroll: tuple[float, int, int] | None = None

    def reset(self) -> None:
        with self._lock:
            self._last_scroll = None

    def match_and_plan(
        self,
        text: str,
        *,
        width: int = 1440,
        height: int = 900,
        pointer: tuple[int, int] | None = None,
        platform: str | None = None,
        app: str | None = None,
    ) -> tuple[Intent, list[str]] | None:
        now = self._clock()
        with self._lock:
            last_scroll = self._last_scroll
        intent = match_instant(
            text,
            last_scroll=last_scroll,
            now=now,
            platform=platform,
            app=app,
        )
        if intent is None:
            return None
        lines = plan_command_lines(intent, width=width, height=height, pointer=pointer)
        if intent.kind in ("scroll", "repeat"):
            dx, dy = resolved_scroll_delta(intent, height)
            with self._lock:
                self._last_scroll = (now, dx, dy)
        return intent, lines


default_instant_tracker = InstantSessionTracker()
