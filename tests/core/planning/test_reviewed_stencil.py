import pytest

from distr.core.db import get_session
from distr.core.db.workflow import PlanWorkspace
from distr.core.planning.interface_conventions import REVIEWED_STENCIL
from distr.core.planning.service import create_item, get_workspace, update_item


def test_reviewed_stencil_is_editable_and_saved_in_the_planning_folder(tmp_path):
    with get_session() as db:
        workspace = PlanWorkspace(board_provider="decisions", board_key="review:stencil", root_path=str(tmp_path))
        db.add(workspace)
        db.commit()
        workspace_id = workspace.id

    source = 'screen "Home" id=reviewed-home\n  heading "Welcome"\n'
    with pytest.raises(ValueError):
        create_item(workspace_id=workspace_id, item_type=REVIEWED_STENCIL, content_format="wire", content="")

    item = create_item(workspace_id=workspace_id, item_type=REVIEWED_STENCIL, content_format="wire", content=source)
    edited = update_item(item["id"], content=source.replace("Welcome", "Hello"), expected_revision=1)
    assert edited["revision_count"] == 2
    assert edited["content"].endswith('heading "Hello"\n')
    assert get_workspace(workspace_id)["items"][0]["db_only"] is True
    # Planning files are the source of truth: the stencil lives in the plan folder (here tmp_path).
    from pathlib import Path
    assert Path(edited["file_path"]).parent == tmp_path.resolve()
    assert Path(edited["file_path"]).read_text().endswith('heading "Hello"\n')
    assert len(list((tmp_path / "history" / str(item["id"])).iterdir())) == 2
