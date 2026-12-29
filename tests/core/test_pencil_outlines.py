from copy import deepcopy
import json

from distr.core.planning.open_pencil_sync import (
    compile_outline, outline_svg, outline_nodes, merge_outline, scene_hash, staged_outlines)


def layout():
    return dict(vw=400,ph=700,records=[
        dict(k=1,p=0,t="body",r=[0,0,400,700]),
        dict(k=2,p=1,t="header",r=[0,0,400,60],lines=[[10,10,80,20,"Search"]]),
        dict(k=3,p=1,t="section",r=[20,80,360,200],gtc="170px 170px"),
        dict(k=4,p=3,t="div",r=[20,80,170,200]),
        dict(k=5,p=3,t="div",r=[200,80,170,200]),
        dict(k=6,p=4,t="input",r=[30,90,100,32],label="Email"),
        dict(k=7,p=1,t="iframe",r=[0,300,200,200],unsupported="inaccessible")])


def test_native_tree():
    doc, refs, unsupported = compile_outline(layout(),"shop")
    nodes = list(outline_nodes(doc))
    assert len({n["id"] for n in nodes}) == len(nodes)
    assert [n["x"] for n in nodes if n["name"]=="Card"] == [0,180]
    assert any(r["layout"].get("gtc") for r in refs.values())
    assert unsupported[0]["reason"]=="inaccessible"
    assert doc==compile_outline(layout(),"shop")[0]
    assert scene_hash(doc) in outline_svg(doc,700)


def test_refresh_and_conflict():
    base = compile_outline(layout(),"shop")[0]
    local = deepcopy(base)
    card = next(n for n in outline_nodes(local) if n["name"]=="Card")
    card["x"]=11
    changed = layout()
    changed["records"][1]["lines"][0][4]="Find"
    new = compile_outline(changed,"shop")[0]
    merged, conflicts = merge_outline(base,local,new)
    assert not conflicts and card in list(outline_nodes(merged))
    assert any(n.get("content")=="Find" for n in outline_nodes(merged))
    next(n for n in outline_nodes(new) if n["name"]=="Card")["x"]=5
    kept, conflicts = merge_outline(base,local,new)
    assert kept==local and conflicts[0].endswith("/x")


def test_preview_gates(tmp_path):
    row = dict(id="item",viewport="desktop",role="guest",route="/",status="candidate",
               unsupported=0,scene="a"*64,preview="b"*64)
    report = dict(project=2,scenes=[row])
    revision = scene_hash(report)
    (tmp_path/(revision+".json")).write_text(json.dumps(report))
    (tmp_path/"history.json").write_text(json.dumps([revision]))
    assert not staged_outlines(2,tmp_path)
    (tmp_path/"reviewed.json").write_text(json.dumps({"/":"item","item":"a"*64,"/missing":"absent"}))
    assert staged_outlines(2,tmp_path)["/"]["status"]=="verified"
    assert staged_outlines(2,tmp_path)["/missing"]["status"]=="missing"
    assert not staged_outlines(3,tmp_path)
    matches = tmp_path/(revision+".matches.json")
    matches.write_text(json.dumps(["item"]))
    assert staged_outlines(2,tmp_path)["/"]["status"]=="missing"
    matches.unlink()
    (tmp_path/"reviewed.json").write_text(json.dumps({"/":"item","item":"old"}))
    assert staged_outlines(2,tmp_path)["/"]["status"]=="missing"

