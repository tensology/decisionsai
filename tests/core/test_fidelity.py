import pytest

from distr.core.planning.fidelity import digest, iou, measure


def fixture():
    row = dict(page_id="orders", route="/orders", role="customer", state="filled",
               viewport="desktop", source="reference")
    item = dict(row, status="candidate")
    marks, nodes, anchors = [], [], {}
    for k, tag in enumerate(["nav", "aside", "button", "button"]):
        x = k*150
        marks.append(dict(key=k, tag=tag, box=[x, 0, 130, 80], parent=1))
        anchors[str(k)] = dict(source=k, tag=tag)
        nodes.append(dict(id=str(k), type="frame", fill="#222222", x=x, y=0, width=130, height=80))
    doc = dict(children=[dict(id="root", type="frame", x=0, y=0, width=1280, height=800, children=nodes)])
    item["scene"] = digest(doc)
    return dict(row, marks=marks, status="verified", size=[1280,800]), item, doc, anchors


def test_reproducible():
    args = fixture()
    first = measure(*args)
    assert first == measure(*args)
    assert first["errors"] == [] and first["fraction"] == 1 and first["sample"] == 4
    assert first["worst"] == 1 and first["median"] == 0
    assert iou([0,0,10,10],[5,0,10,10]) == pytest.approx(1/3)


@pytest.mark.parametrize("change", ["login","guest","sidebar","grid","empty","synthetic","self",
                                     "clip","order","digest","navigation","blocked"])
def test_reject(change):
    ref, item, doc, anchors = fixture()
    nodes = doc["children"][0]["children"]
    if change == "login":
        item.update(page_id="login",route="/login")
    elif change == "guest":
        item["role"] = "guest"
    elif change == "sidebar":
        nodes.pop(1)
    elif change == "navigation":
        nodes.pop(0)
    elif change == "grid":
        nodes[-1].update(x=300,y=100)
    elif change == "empty":
        doc["children"].clear()
    elif change == "synthetic":
        item["themed"] = True
    elif change == "self":
        item["source"] = ref["source"] = digest(doc)
    elif change == "clip":
        nodes[-1]["width"] -= 3
    elif change == "order":
        nodes.reverse()
    elif change == "digest":
        nodes[-1]["fill"] = "#FFFFFF"
    elif change == "blocked":
        ref["status"] = "blocked"
    if change != "digest":
        item["scene"] = digest(doc)
    assert measure(ref, item, doc, anchors)["errors"]


def test_reviews_require_independence_and_recheck():
    from distr.core.planning.fidelity import decision
    ref, item, doc, anchors = fixture()
    row = dict(item, **measure(ref, item, doc, anchors), pair="pair")
    row["status"] = "needs_review"
    data = {"rows":[row]}
    def review(reviewer="reviewer", marks=(0,1,2,3)):
        return decision(data, "pair", reviewer, "author", "approve", "Inspected", marks)
    with pytest.raises(ValueError):
        review("author")
    with pytest.raises(ValueError):
        review(marks=[0])
    original = review()
    row["errors"].append("Stale")
    assert original["audit"] != digest(data)
    with pytest.raises(ValueError):
        review()
    assert decision(data, "pair", "reviewer", "author", "revoke", "Stale", [])["verdict"] == "revoke"

