"""N6 phase 1: server-side wire validation in update_item and the trailing decisions-flow sidecar (temp DB)."""
import json

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from distr.core.planning import service
from distr.core.planning.validation import PlanValidationError, validate_flow_sidecar, validate_wireframe
from distr.gui.web.routes.development.planning import register_routes
from tests.core.test_planning_workspace import plan_workspace_db  # noqa: F401

PAGE = 'screen "Customers" id=customers route=/customers\n  #| Lists every **customer**.\n  heading "Customers"\n'


def side(nodes, prefix="# decisions-flow:"):
    return f"{prefix} {json.dumps({'v': 1, 'nodes': nodes}, sort_keys=True, separators=(',', ':'))}\n"


def test_wire_parser_ignores_description_and_sidecar():
    with_meta = PAGE + side({"customers": {"shape": "diamond", "note": "Admins only"}})
    assert validate_wireframe(with_meta) == validate_wireframe(PAGE)


@pytest.mark.parametrize("content,fmt,message", [
    (PAGE + side({"customers": {}}) + side({"customers": {}}), "wire", "Only one flow metadata line"),
    (PAGE + side({"customers": {}}) + '  text "after"\n', "wire", "must be the last line"),
    (PAGE + "# decisions-flow: {nope\n", "wire", "not valid JSON"),
    (PAGE + "# decisions-flow: " + json.dumps({"v": 1, "nodes": {"customers": {"note": "x" * 500}}, "pad": "y" * 17000}) + "\n", "wire", "larger than 16 KB"),
    (PAGE + side({"customers": {"shape": "hexagon"}}), "wire", 'Unknown node shape "hexagon"'),
    ("flowchart LR\n  A{Ok?} --> B\n" + side({"A": {"shape": "diamond"}}, "%% decisions-flow:"), "mermaid", "set in the diagram itself"),
    (PAGE + side({"customers": {"image": "42"}}), "wire", "Image 42 is not an attachment"),
    (PAGE + side({"customers": {"note": "x" * 2001}}), "wire", "longer than 2000 characters"),
    (PAGE + side({"customers": {"colour": "red"}}), "wire", 'Unknown flow metadata field "colour"'),
    (PAGE + side({"customers": {"refs": ["ok", "bad id!"]}}), "wire", '"refs" for "customers" must be a list'),
    (PAGE + side({"customers": {"refs": "characters"}}), "wire", '"refs" for "customers" must be a list'),
    (PAGE + side({"customers": {"source": "gen-board"}}), "wire", '"source" for "customers" must be'),
    (PAGE + side({"customers": {"order": -1}}), "wire", '"order" for "customers" must be a whole number'),
    (PAGE + side({"customers": {"start_s": -2}}), "wire", '"start_s" for "customers" must be a number'),
    (PAGE + "# decisions-flow: " + json.dumps({"v": 1, "nodes": {}, "extra": 1}) + "\n", "wire", 'Unknown flow metadata field "extra"'),
    (PAGE + "# decisions-flow: " + json.dumps({"v": 2, "nodes": {}}) + "\n", "wire", '"v": 1'),
    (PAGE + side({"9bad": {}}), "wire", "must start with a letter"),
    (PAGE + side({"customers": {"links": {"saved": "x" * 121}}}), "wire", "at most 120"),
])
def test_sidecar_rejections(content, fmt, message):
    with pytest.raises(PlanValidationError, match=message.replace("(", r"\(").replace('"', '"')):
        validate_flow_sidecar(content, fmt, asset_ids={"7"})


def test_storyboard_shot_fields_are_accepted():
    """Shot timing, model, linked assets (refs) and manual frame order live in the board's sidecar and must pass the server check."""
    shots = 'screen "Intro (0.0s-2.0s)" id=shot_1 route=/shot/1\n  heading "Intro"\n'
    meta = {"shot_1": {"start_s": 0, "end_s": 2.5, "model": "pixazo:nano-banana-2", "refs": ["characters", "palette"], "source": "41:n3", "order": 0}}
    assert validate_flow_sidecar(shots + side(meta), "wire", asset_ids=set()) == []


def test_storyboard_camera_keyframes_are_accepted():
    """Screen-Studio camera push-in keyframes live on the wire shot node and must survive Cutroom saves."""
    shots = 'screen "Intro (0.0s-2.0s)" id=shot_1 route=/shot/1\n  heading "Intro"\n'
    keys = [{"t": 0.0, "zoom": 1.0, "x": 50, "y": 50}, {"t": 2.2, "zoom": 1.55, "x": 45, "y": 62}]
    meta = {"shot_1": {"start_s": 0, "end_s": 2.5, "camera_keyframes": keys}}
    assert validate_flow_sidecar(shots + side(meta), "wire", asset_ids=set()) == []
    bad = {"shot_1": {"start_s": 0, "end_s": 2.5, "camera_keyframes": [{"t": 0, "zoom": 99, "x": 50, "y": 50}]}}
    with pytest.raises(PlanValidationError):
        validate_flow_sidecar(shots + side(bad), "wire", asset_ids=set())


def test_valid_sidecar_and_orphan_warnings_only():
    ok = PAGE + side({"customers": {"shape": "diamond", "image": "7", "note": "Admins", "links": {"saved": "on save"}}})
    assert validate_flow_sidecar(ok, "wire", asset_ids={"7"}) == []
    orphan = PAGE + side({"customers": {}, "gone": {"shape": "circle"}})
    assert validate_flow_sidecar(orphan, "wire", asset_ids=set()) == ['Flow metadata for "gone" has no matching node; it will be removed on the next edit.']
    mermaid = "flowchart LR\n  A{Ok?} -->|yes| B([Done])\n" + side({"A": {"note": "check"}, "Z": {}}, "%% decisions-flow:")
    assert validate_flow_sidecar(mermaid, "mermaid", asset_ids=set()) == ['Flow metadata for "Z" has no matching node; it will be removed on the next edit.']
    assert validate_flow_sidecar(PAGE, "wire") == []                         # absent sidecar: nothing to do


@pytest.fixture
def wire_item(plan_workspace_db):
    workspace = service.ensure_workspace(board_key="decisions:71", board_provider="decisions", board_name="Flow", project_id=plan_workspace_db["project_id"])
    return service.create_item(workspace_id=workspace["id"], item_type="wireframe", title="Customers", content=PAGE)


@pytest.fixture
def client(plan_workspace_db):
    app = FastAPI(); router = APIRouter(prefix="/api"); register_routes(router, None); app.include_router(router)
    with TestClient(app) as c:
        yield c


def test_update_item_validates_wire_and_sidecar(client, wire_item):
    url = f"/api/workflows/studio/plan-items/{wire_item['id']}"
    bad_wire = client.patch(url, json={"content": 'screen "X"\n  wobble "nope"\n', "expected_revision": 1})
    assert bad_wire.status_code == 422 and "Invalid wireframe" in bad_wire.json()["detail"]
    bad_meta = client.patch(url, json={"content": PAGE + side({"customers": {"shape": "star"}}), "expected_revision": 1})
    assert bad_meta.status_code == 422 and "Unknown node shape" in bad_meta.json()["detail"]
    no_asset = client.patch(url, json={"content": PAGE + side({"customers": {"image": "99"}}), "expected_revision": 1})
    assert no_asset.status_code == 422 and "not an attachment of this project" in no_asset.json()["detail"]
    good = client.patch(url, json={"content": PAGE + side({"customers": {"shape": "diamond"}, "old": {}}), "expected_revision": 1})
    assert good.status_code == 200
    body = good.json()
    assert body["revision_count"] == 2 and "#| Lists every **customer**." in body["content"]
    assert body["validation_warnings"] == ['Flow metadata for "old" has no matching node; it will be removed on the next edit.']
    stale = client.patch(url, json={"content": PAGE, "expected_revision": 1})
    assert stale.status_code == 409


def test_agent_edits_validate_the_sidecar(wire_item):
    detail = service.get_workspace(wire_item["workspace_id"])
    revisions = {str(i["id"]): i["revision_count"] for i in detail["items"]}
    with pytest.raises(PlanValidationError, match="Unknown node shape"):
        service.apply_agent_edits(wire_item["workspace_id"], edits=[{"id": wire_item["id"], "content": PAGE + side({"customers": {"shape": "star"}})}],
                                  expected_revisions=revisions, instruction="t")
    results = service.apply_agent_edits(wire_item["workspace_id"], edits=[{"id": wire_item["id"], "content": PAGE + side({"customers": {"shape": "oval"}})}],
                                        expected_revisions=revisions, instruction="t")
    assert results[0]["revision_count"] == 2 and "validation_warnings" not in results[0]


def test_generative_board_text_passes_page_outline_checks():
    """A generative board is a page-outline item whose text is a board-type line plus a graph line."""
    from distr.core.planning.validation import validate_wireframe
    graph = {"v": 1, "nodes": [{"id": "n1", "kind": "prompt", "x": 0, "y": 0, "text": "orb"}, {"id": "n2", "kind": "image", "x": 300, "y": 0}], "wires": [{"from": "n1", "to": "n2"}]}
    text = "# decisions-board: generative\n# decisions-graph: " + json.dumps(graph) + "\n"
    assert validate_wireframe(text) == []
    assert validate_flow_sidecar(text, "wire", asset_ids=set()) == []


def test_frames_sidecar_validation():
    valid_payload = {
        "v": 1,
        "nodes": {"customers": {"note": "Primary list"}},
        "frames": [
            {"id": "frame-1", "title": "Customer Flow", "x": 10, "y": 20, "w": 480, "h": 320, "color": "orange", "order": 0},
        ],
    }
    line = f"# decisions-flow: {json.dumps(valid_payload, sort_keys=True, separators=(',', ':'))}\n"
    assert validate_flow_sidecar(PAGE + line, "wire", asset_ids=set()) == []

    bad_cases = [
        ({"v": 1, "nodes": {}, "frames": "nope"}, "must be a list"),
        ({"v": 1, "nodes": {}, "frames": [{"id": "9bad", "title": "X", "x": 0, "y": 0, "w": 100, "h": 100}]}, "valid id"),
        ({"v": 1, "nodes": {}, "frames": [{"id": "f1", "title": "", "x": 0, "y": 0, "w": 100, "h": 100}]}, "title of 1 to 80"),
        ({"v": 1, "nodes": {}, "frames": [{"id": "f1", "title": "X", "x": 0, "y": 0, "w": 20, "h": 100}]}, "numeric \"w\" >= 40"),
        ({"v": 1, "nodes": {}, "frames": [{"id": "f1", "title": "X", "x": 0, "y": 0, "w": 100, "h": 100, "color": "pink"}]}, "unknown color"),
        ({"v": 1, "nodes": {}, "frames": [{"id": "f1", "title": "X", "x": 0, "y": 0, "w": 100, "h": 100}, {"id": "f1", "title": "Y", "x": 0, "y": 0, "w": 100, "h": 100}]}, "Duplicate flow frame id"),
    ]
    for payload, msg in bad_cases:
        bad_line = f"# decisions-flow: {json.dumps(payload, separators=(',', ':'))}\n"
        with pytest.raises(PlanValidationError, match=msg):
            validate_flow_sidecar(PAGE + bad_line, "wire", asset_ids=set())
