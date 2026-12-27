"""Phase 4 tests: SafeGZip pre-compressed media bypass, vendor/asset caching, and CSS virtualization."""

from __future__ import annotations

from pathlib import Path


def test_server_bypasses_gzip_for_precompressed_media_and_caches_vendor_assets():
    source = Path("distr/gui/web/server.py").read_text(encoding="utf-8")
    assert "_PRECOMPRESSED_EXTENSIONS" in source
    assert '".webm"' in source
    assert '".webp"' in source
    assert 'path.startswith("/static/vendor/") or path.startswith("/assets/")' in source
    assert "max-age=86400, stale-while-revalidate=604800" in source


def test_development_transcript_enables_css_content_visibility_virtualization():
    css = Path("distr/gui/web/static/development/threads/styles.css").read_text(encoding="utf-8")
    assert "content-visibility: auto;" in css
    assert "contain-intrinsic-size: auto 120px;" in css
