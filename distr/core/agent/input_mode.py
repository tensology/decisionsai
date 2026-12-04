"""Recognize direct requests to change the conversational microphone mode."""

import re


_MODE = r"(?:ptt|push[ -]to[ -]talk|continuous|hands[ -]free)"
# Spoken requests arrive with filler in front ("Okay, can you ...").
_FILLER = r"(?:(?:okay|ok|so|um|uh|yeah|yep|right|well|hey)[,.]? )*"
_REQUEST_PREFIX = r"(?:(?:can|could|would) you )?(?:please )?"
_REQUEST_SUFFIX = r"(?: please)?[.!?]*"
_TOGGLE_REQUEST = re.compile(
    _FILLER + _REQUEST_PREFIX + r"(?:change|switch|toggle) (?:the )?mode" + _REQUEST_SUFFIX
)
# Source mode is optional and may appear without "from" ("switch continuous mode
# to push to talk"); requiring the literal "from" made the tool reject the most
# natural phrasing with "requires a direct user request".
_SOURCE_MODE = rf"(?:from )?(?:the )?{_MODE}(?: mode)?"
_MODE_REQUEST = re.compile(
    _FILLER
    + _REQUEST_PREFIX
    + r"(?:(?:switch|change|swap|go|set|return|enable|keep|put|turn)"
    + r"(?: it| the mode)?(?: over| back)?"
    + rf"(?: {_SOURCE_MODE})?"
    + r"(?: to| into| in)? )?(?:the )?"
    + rf"(?P<target>{_MODE})(?: mode)?"
    + _REQUEST_SUFFIX
)


def requested_input_mode(text: str) -> str | None:
    normalized = " ".join(text.lower().split())
    if _TOGGLE_REQUEST.fullmatch(normalized):
        return "toggle"
    match = _MODE_REQUEST.fullmatch(normalized)
    if match:
        target = match["target"].replace("-", " ")
        return "ptt" if target in {"ptt", "push to talk"} else "continuous"
    return None
