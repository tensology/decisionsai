"""Performance & Refactor Engine Phase 3: DOM patching, render metrics, bounded lists."""

from __future__ import annotations

from pathlib import Path


def test_sticky_info_uses_keyed_dom_patch_and_delegated_events():
    sticky = Path("distr/gui/web/static/development/threads/sticky-info.js").read_text(encoding="utf-8")
    assert "patchChildren(host, html)" in sticky
    assert "recordRender('sticky-info'" in sticky
    assert "bindHostEvents(host)" in sticky
    assert "host.innerHTML" not in sticky
    assert "data-overview-events" not in sticky  # dataset guard is used instead
    assert "overviewEventsBound" in sticky


def test_incoming_uses_patch_children_bounded_lists_and_render_metrics():
    source = Path("distr/gui/web/static/development/incoming/index.js").read_text(encoding="utf-8")
    css = Path("distr/gui/web/static/development/incoming/styles.css").read_text(encoding="utf-8")
    assert "patchChildren(list, whatsappHtml)" in source
    assert "patchChildren(gmailList, gmailHtml)" in source
    assert "patchChildren(mailshotList, mailshotHtml)" in source
    assert "recordRender('incoming.workspace'" in source
    assert "incomingWhatsAppLimit" in source and "incoming-show-more" in source
    assert "data-patch-key" in source
    assert "incomingRowBound" in source and "incomingThreadBound" in source
    assert "content-visibility: auto" in css and ".incoming-show-more" in css


def test_dom_patch_returns_change_stats_and_render_metrics_exports_snapshot():
    dom = Path("distr/gui/web/static/development/shell/dom-patch.js").read_text(encoding="utf-8")
    metrics = Path("distr/gui/web/static/development/shell/render-metrics.js").read_text(encoding="utf-8")
    assert "const stats = { inserted: 0, updated: 0, removed: 0 }" in dom
    assert "return stats" in dom
    assert "renderMetricsSnapshot" in metrics and "window.DecisionsRenderMetrics" in metrics
