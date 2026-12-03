"""Resolve the AEC switch against the current listening mode."""


def voice_processing_enabled(hands_free: bool, mode: str = "auto") -> bool:
    mode = str(mode).strip().lower()
    if mode == "on":
        return True
    if mode == "off":
        return False
    return bool(hands_free)
