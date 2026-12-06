"""Recognize direct requests to change the conversational microphone mode."""

import re


_PTT = r"(?:ptt|push[ -](?:to|the)[ -](?:talk|torque))"
_CONTINUOUS = r"(?:continuous|hands[ -]free)"
_MODE = rf"(?:{_PTT}|{_CONTINUOUS})"
# Spoken requests arrive with filler or addressee in front ("Okay, hey Oracle, can you ...").
_FILLER = r"(?:(?:okay|ok|so|um|uh|yeah|yep|right|well|hey|oracle)[,.]? )*"
_REQUEST_PREFIX = r"(?:(?:can|could|would) you )?(?:please )?"
_REQUEST_SUFFIX = rf"(?:[,]? not (?:the )?{_MODE}(?: mode)?)?(?: for me| now| please)*[.!?]*"
# Optional trailing conversational rationale ("... because it's noisy", ", I'm in a meeting").
_TRAILING_REASON = r"(?:(?:,\s*|\s+)(?:because|since|so|as|while|it'?s|i'?m|the\s+room)\b.*)?"
_TOGGLE_REQUEST = re.compile(
    _FILLER + _REQUEST_PREFIX + r"(?:change|switch|toggle|flip) (?:the )?(?:input |voice |listening )?mode(?: back)?" + _REQUEST_SUFFIX + _TRAILING_REASON
)
# Off/disable requests map to the opposite mode ("turn off continuous mode" -> ptt).
_DISABLE_REQUEST = re.compile(
    _FILLER
    + _REQUEST_PREFIX
    + r"(?:turn off|switch off|disable|stop|exit|leave|quit) (?:the )?"
    + rf"(?P<disabled>{_MODE})(?: mode)?"
    + _REQUEST_SUFFIX
    + _TRAILING_REASON
)
# Source mode is optional and may appear without "from" ("switch continuous mode
# to push to talk"); requiring the literal "from" made the tool reject the most
# natural phrasing with "requires a direct user request".
_SOURCE_MODE = rf"(?:from )?(?:the )?{_MODE}(?: mode)?"
_MODE_REQUEST = re.compile(
    _FILLER
    + _REQUEST_PREFIX
    + r"(?:(?:switch|change|swap|flip|go|set|return|enable|keep|put|turn|use)"
    + r"(?: me| it| the mode| this)?(?: over| back| on)?"
    + rf"(?: {_SOURCE_MODE})?"
    + r"(?: to| into| in| on)? )?(?:the )?"
    + rf"(?P<target>{_MODE})(?: mode)?"
    + _REQUEST_SUFFIX
    + _TRAILING_REASON
)


def _is_ptt_token(token: str) -> bool:
    norm = token.replace("-", " ")
    return norm == "ptt" or norm.startswith("push ")


def requested_input_mode(text: str) -> str | None:
    raw = str(text or "")
    if "user reply:" in raw.lower():
        raw = re.split(r"user reply:\s*", raw, maxsplit=1, flags=re.IGNORECASE)[-1]
    normalized = " ".join(raw.lower().split())
    if _TOGGLE_REQUEST.fullmatch(normalized):
        return "toggle"
    disabled = _DISABLE_REQUEST.fullmatch(normalized)
    if disabled:
        return "continuous" if _is_ptt_token(disabled["disabled"]) else "ptt"
    match = _MODE_REQUEST.fullmatch(normalized)
    if match:
        return "ptt" if _is_ptt_token(match["target"]) else "continuous"
    return None
