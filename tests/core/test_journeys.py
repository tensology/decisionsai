"""Journey evidence must survive failed replays and remain separate from review."""
import json
import sys
from pathlib import Path

import pytest

from distr.core.codegraph.project_graph import ProjectGraph
from distr.core.planning.journeys import Budget, compile_graph, reachable, stop_reason

sys.path.insert(0, str(Path(__file__).resolve().parents[2]/"scripts"))
from trace_journeys import operate
sys.path.pop(0)


def sample(removed=False, previous=None, disabled=False, source="hash"):
    inv = dict(project=2, templates=[dict(id="a",route="/"),dict(id="b",route="/basket")])
    job = dict(page_id="a",role="guest",state="empty",path="/",fixture="public",viewport="phone")
    cat = dict(inventory="v1",results=[dict(job=job,status="verified",viewport="hash")])
    control = dict(name="Basket", role="link",target="/basket",kind="menu",disabled=disabled,ambiguous=False)
    capture = dict(job=job,evidence="hash",status="verified",controls=[] if removed else [control])
    edge = dict(flow="public",origin="/",action="Basket",destination="/basket",observed="/basket",
                role="guest",after_role="guest",selector="link=Basket",precondition="empty",kind="menu",
                scope="public",source=source,result="verified",evidence="trace",viewport="phone")
    return compile_graph(inv,cat,[capture],[edge],previous)


def test_removal_and_role_isolation():
    first = sample()
    assert first["roles"]["guest"]["reached"] == ["/","/basket"]
    assert reachable(first["matrix"],["/"],"customer") == ["/"]
    changed = sample(True,first)
    assert changed["roles"]["guest"]["reached"] == ["/"]
    assert changed["invalidated"] == [first["matrix"][-1]["id"]]
    assert changed["matrix"][-1]["result"] == "failed"
    assert changed["matrix"][0]["result"] == "inferred"


def test_disabled_or_stale_control_cannot_retain_verification():
    for graph in (sample(disabled=True), sample(source="old")):
        assert graph["matrix"][-1]["result"] == "failed"
        assert graph["roles"]["guest"]["reached"] == ["/"]


def test_no_cross_viewport_path():
    pages = ["/", "/shop", "/basket"]
    inv = dict(project=2, templates=[dict(id=p,route=p) for p in pages])
    cat = dict(inventory="v1",results=[])
    captures, traces = [], []
    for origin, target, size in [("/", "/shop", "desktop"), ("/shop", "/basket", "phone")]:
        job = dict(page_id=origin,role="guest",state="public",path=origin,fixture="public",viewport=size)
        cat["results"].append(dict(job=job,status="verified",viewport=size))
        control = dict(name="Go",role="link",target=target,kind="action",disabled=False,ambiguous=False)
        captures.append(dict(job=job,evidence=size,status="verified",controls=[control]))
        traces.append(dict(flow="public",origin=origin,destination=target,observed=target,role="guest",
                           after_role="guest",selector="link=Go",precondition="public",kind="action",
                           scope="public",source=size,result="verified",evidence="trace",viewport=size))
    role = compile_graph(inv,cat,captures,traces)["roles"]["guest"]
    assert role["reached"] == ["/", "/shop"]
    assert role["viewports"]["phone"]["reached"] == []


def test_review_and_reversal(tmp_path):
    a = sample()
    b = sample(True,a)
    for graph in (a,b):
        (tmp_path/(graph["revision"]+".json")).write_text(json.dumps(graph))
    history = tmp_path/"history.json"
    history.write_text(json.dumps([a["revision"], b["revision"]]))
    edge = b["matrix"][-1]["id"]
    operate(tmp_path,2,"confirmed",edge)
    reviews = json.loads((tmp_path/"reviews.json").read_text())
    project = ProjectGraph.__new__(ProjectGraph)
    project.project = "2"
    reviewed = project.journey_edges(b,reviews)[-1]
    assert reviewed["review"] == "confirmed" and reviewed["uncertain"]
    with pytest.raises(ValueError):
        project.journey_edges(dict(b,project=99))
    operate(tmp_path,2,"unresolved",edge)
    operate(tmp_path,2,"rollback")
    assert json.loads(history.read_text()) == [a["revision"]]
    assert json.loads((tmp_path/(b["revision"]+".json")).read_text()) == b


def test_limits_and_stops():
    loop = Budget(visits=2)
    assert [loop.enter("a") for _ in range(3)] == ["","","visit_limit"]
    assert Budget(depth=0).enter("a") == "depth_limit"
    assert Budget(seconds=0).enter("a") == "time_limit"
    assert stop_reason(dict(target="external")) == "external"
    assert stop_reason(dict(target="/delete",name="Delete")) == "destructive"
    assert stop_reason(dict(target="",name="",ambiguous=True)) == "ambiguous"
    edges = [dict(origin=x,destination=y,observed=y,role="guest",result="verified",kind="action")
             for x,y in [("a","b"),("b","a")]]
    assert reachable(edges,["a"],"guest") == ["a","b"]
