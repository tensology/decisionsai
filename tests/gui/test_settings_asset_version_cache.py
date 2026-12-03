"""Static asset cache-busting must never be hand-maintained.

Versioned static URLs are served ``immutable`` for a year, so a stale ``?v=``
token leaves the browser running old JS after a source edit (this is what made
the voice-player switch appear but do nothing). The settings page therefore uses
one server-computed token.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

SETTINGS_TEMPLATE = (
    Path(__file__).resolve().parents[2] / "distr" / "gui" / "web" / "templates" / "settings" / "settings.html"
)


@pytest.mark.skipif(not SETTINGS_TEMPLATE.is_file(), reason="settings template not present")
def test_settings_assets_use_the_computed_cache_token():
    html = SETTINGS_TEMPLATE.read_text()
    tokens = re.findall(r"\?v=([^\"'&]+)", html)
    assert tokens, "settings.html declares no versioned assets"
    assert all(token.strip() == "{{ static_v }}" for token in tokens), sorted(set(tokens))


@pytest.mark.skipif(not SETTINGS_TEMPLATE.is_file(), reason="settings template not present")
def test_no_hand_written_dates_in_version_tokens():
    html = SETTINGS_TEMPLATE.read_text()
    assert not re.search(r"\?v=\d{6,}", html), "a hand-written date token is back"