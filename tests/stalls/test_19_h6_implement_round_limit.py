"""H6: Per-step round limit defaults to 60 for implement UI slices."""
from __future__ import annotations

import json

from distr.core.db.workflow import AutoWorkflowRun
from distr.core.workflow.run_limits import (
    TOOL_ROUNDS_MAX_IMPLEMENT_UI,
    run_limits_for_scope,
)
from tests.stalls.conftest import seed_workflow_graph


def test_h6_implement_ui_slice_defaults_to_60_rounds(isolated_db, temp_git_repo):
    assert TOOL_ROUNDS_MAX_IMPLEMENT_UI == 60
    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=2, ticket_count=1)
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            current_step_id=seeded["steps"][0].id,
            run_data=json.dumps({
                "run_contract": {"ui_slice": True},
            }),
        )
        db.add(run)
        db.commit()

        limits = run_limits_for_scope(run_id=run.id, step_id=seeded["steps"][0].id, step_role="implement", session=db)
        assert limits.tool_rounds == 60

        # Explicit per-step override still wins over default 60
        run.run_data = json.dumps({
            "run_contract": {"ui_slice": True},
            "run_limits": {"by_role": {"implement": {"TOOL_ROUNDS_MAX_VERIFY_DEPLOY": 75, "TOOL_ROUNDS_MAX": 75}}},
        })
        db.commit()
        override_limits = run_limits_for_scope(run_id=run.id, step_id=seeded["steps"][0].id, step_role="implement", session=db)
        assert override_limits.tool_rounds == 75
