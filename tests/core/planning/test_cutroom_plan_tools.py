"""Exercise both planning tools through their public dispatch entries."""
import json
from unittest.mock import Mock

import pytest

from distr.core.planning import plan_tools, service


@pytest.fixture
def board(monkeypatch):
    node = dict(start_s=0, end_s=10.08, start_frame="a", mid_frame="b", end_frame="c", end_hold=True)
    item = dict(id=252, item_type="wireframe", content_format="wire", revision_count=15,
                content="# decisions-flow: " + json.dumps({"nodes": {"hero": node}}))
    monkeypatch.setattr(plan_tools, "resolve_workspace", lambda folder: 32)
    monkeypatch.setattr(service, "get_workspace", lambda wid: {"items": [item] if wid == 32 else []})
    monkeypatch.setattr(service, "update_item", Mock(return_value={"revision_count": 16}))
    return item


def test_cutroom_references_and_preview(board):
    info = plan_tools.DISPATCH["cutroom_inspect"](item_id=252)
    assert info["ok"] and info["revision"] == 15 and info["shot_count"] == 1
    shot = info["shots"][0]
    assert [shot[k] for k in ("start_frame", "mid_frame", "end_frame", "end_hold")] == ["a", "b", "c", True]
    edit = plan_tools.DISPATCH["cutroom_edit_ops"]
    ops = [dict(op="add_marker", time_s=211/24, title="Release")]
    preview = edit(item_id=252, ops=ops)
    assert preview["dry_run"] and preview["after_markers"] == 1 and not preview["duration_delta_s"]
    service.update_item.assert_not_called()
    assert edit(item_id=252, ops=ops, dry_run=False)["revision"] == 16
    args = service.update_item.call_args.kwargs
    assert args["workspace_id"] == 32 and args["expected_revision"] == 15
    assert "Release" in args["content"]


@pytest.mark.parametrize("case", ["other_workspace", "generative", "document"])
def test_cutroom_scope(board, monkeypatch, case):
    if case == "other_workspace":
        monkeypatch.setattr(plan_tools, "resolve_workspace", lambda folder: 99)
    elif case == "generative":
        board["content"] = "# decisions-board: generative\n" + board["content"]
    else:
        board["item_type"] = "document"
    assert not plan_tools.DISPATCH["cutroom_inspect"](item_id=252)["ok"]
    result = plan_tools.DISPATCH["cutroom_edit_ops"](item_id=252, ops=[], dry_run=False)
    assert not result["ok"] and "not found" in result["summary"]
    service.update_item.assert_not_called()
