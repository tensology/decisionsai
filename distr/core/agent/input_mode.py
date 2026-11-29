"""Recognize direct requests to change the conversational microphone mode."""

import re


_MODE = r"(?:ptt|push[ -]to[ -]talk|continuous|hands[ -]free)"
_REQUEST_PREFIX = r"(?:(?:can|could|would) you )?(?:please )?"
_REQUEST_SUFFIX = r"(?: please)?[.!?]*"
_TOGGLE_REQUEST = re.compile(_REQUEST_PREFIX + r"(?:change|switch|toggle) (?:the )?mode" + _REQUEST_SUFFIX)
_MODE_REQUEST = re.compile(
    _REQUEST_PREFIX
    + r"(?:(?:switch|change|swap|go|set|return|enable|keep)"
    + r"(?: it| the mode)?(?: over| back)?"
    + rf"(?: from (?:the )?{_MODE}(?: mode)?)?"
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
