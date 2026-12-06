from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_intake_is_not_a_top_level_web_product():
    base = (ROOT / "distr/gui/web/templates/base.html").read_text()

    assert 'href="/intake/"' not in base
    assert "Work Intake" not in base


def test_observability_is_not_named_as_a_work_queue():
    base = (ROOT / "distr/gui/web/templates/base.html").read_text()
    routes = (ROOT / "distr/gui/web/routes/observability.py").read_text()

    assert "/api/diagnostics/ui-stall" in base
    assert '@router.post("/diagnostics/ui-stall")' in routes
    assert "/work-intake/items" not in routes
    assert "/work-intake/ingest" not in routes
