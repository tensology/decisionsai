from pathlib import Path
from tests.development_assets import development_assets, development_template


ROOT = Path(__file__).resolve().parents[2]


def test_workflows_execution_menu_exposes_open_ticket_respond_and_kind_routed_cancel():
    source = development_assets(".js")

    assert 'aria-label="What you can do with this run"' in source
    assert '>Open</a>' in source
    assert '>Related ticket</a>' in source
    assert '>Continue / Respond</a>' in source
    assert "run.cancellation_target?.url" in source
    assert "api(button.dataset.activeExecutionCancel" in source

