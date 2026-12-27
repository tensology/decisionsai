"""Settings migration for legacy selected_oracle values.

Maps old GIF filenames and retired built-in skins to their current folders.

Requirements: 13.1, 13.2, 13.3
"""

from __future__ import annotations

import re

_GIF_PATTERN = re.compile(r"^\d+\.gif$")
RETIRED_SKIN_REPLACEMENTS = {
    "clippy": "superhero",
    "madame-patate": "rusty",
    "masko": "rusty",
    "nugget": "rusty",
}


def migrate_selected_oracle(value: str | None) -> str:
    """Map a legacy ``selected_oracle`` value to a skin folder name.

    * ``None`` or empty string → ``"oracle"``
    * GIF filename like ``"0.gif"``, ``"1.gif"``, ``"12.gif"`` → ``"oracle"``
    * Retired built-in skin → replacement
    * Anything else (already a folder name) → returned unchanged
    """
    if not value:
        return "oracle"

    if _GIF_PATTERN.match(value):
        return "oracle"

    return RETIRED_SKIN_REPLACEMENTS.get(value, value)
