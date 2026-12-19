"""Per-beat content type for a storyboard that mixes presentation and 3D intro.

A rotating logo is a presentation treatment. A 3D intro beat needs camera,
object, and light motion instead. Hybrid beats may contain both, but the
logo spin itself stays on the presentation portion.
"""

CONTENT_TYPES = ("presentation", "intro_3d", "hybrid")

_PRESENTATION = ("slide", "chapter", "screenshot", "caption", "logo", "wordmark", "lockup", "badge", "title card")
_INTRO = ("3d", "intro", "camera", "llama", "oracle", "orb", "wet", "lighting", "mascot", "jump", "stage")
_ALIASES = {
    "2d": "presentation",
    "presentation_2d": "presentation",
    "static": "presentation",
    "3d": "intro_3d",
    "intro": "intro_3d",
    "mix": "hybrid",
    "mixed": "hybrid",
}


def infer_content_type(text: str) -> str:
    low = (text or "").lower()
    presentation = any(word in low for word in _PRESENTATION)
    intro = any(word in low for word in _INTRO)
    if presentation and intro:
        return "hybrid"
    if intro:
        return "intro_3d"
    if presentation:
        return "presentation"
    return "hybrid"


def normalize_content_type(value, text: str = "") -> str:
    key = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    key = _ALIASES.get(key, key)
    if key in CONTENT_TYPES:
        return key
    return infer_content_type(text)


def logo_spin_ok(content_type: str) -> bool:
    return content_type == "presentation"


def previs_mismatch(content_type: str, *, spins: bool) -> str | None:
    if spins and not logo_spin_ok(content_type):
        return "Logo spin is only valid on a presentation beat, not a 3D intro beat."
    return None
