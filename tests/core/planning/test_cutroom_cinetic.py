import json

import pytest

from distr.core.planning import cutroom_cinetic as cc, cutroom_director as cd, plan_tools as pt


def test_read_only_commands():
    assert cd.review_request("[Cutroom context: {}]\n\n/cinetic v023 v021")
    assert cc.direct_request("/cinetic v025 against v024") == "cutroom_cinetic v024"
    assert cc.direct_request("/cinetic") == "cutroom_cinetic"
    assert cc.direct_request("apply my edit") is None
    assert not cd.review_request("move a layer")
    assert cc.REQUEST.fullmatch("cutroom_cinetic v024")[1] == "v024"
    assert not cc.REQUEST.fullmatch("cutroom_cinetic ../../other")
    assert "cutroom_cinetic" in pt.TOOL_SCHEMAS


def test_reject_invalid_version(tmp_path):
    with pytest.raises(ValueError):
        cc.check(tmp_path, 252, "../secret")


def test_wrong_board(tmp_path, monkeypatch):
    monkeypatch.setattr(pt, "cutroom_inspect", lambda *a, **k: dict(ok=False, summary="other board"))
    monkeypatch.setattr(cc, "check", lambda *a: pytest.fail("should not read media"))
    r = pt.DISPATCH["cutroom_cinetic"](42, project_folder=tmp_path)
    assert not r["ok"] and r["summary"] == "other board"


def test_pair_and_cleanup(tmp_path, monkeypatch):
    temp = []
    def source(folder, board, version):
        path = folder / (version + ".mp4")
        path.write_bytes(version.encode())
        return path, version

    def run(script, *args, cwd):
        temp.append(cwd)
        if script == "review.py":
            (cwd/"proof").mkdir()
            (cwd/"proof/report.json").write_text(json.dumps(dict(
                errors=["peak"], frames=24, fps=24, inspect=dict(largest_changes=list(range(100))))))
            return 1
        assert script == "study.py"
        (cwd/"motion.json").write_text('[{"frames":24,"tracked_fraction":0.2,"samples":[1]}]')
        return 0

    monkeypatch.setattr(cc, "source", source)
    monkeypatch.setattr(cc, "_run", run)
    report = cc.check(tmp_path, 42, "v002", "v001")
    a, b = report["previews"]
    assert a["version"] == "v002" and b["version"] == "v001"
    assert a["sha256"] != b["sha256"] and a["errors"] == ["peak"]
    assert a["motion"] == {"tracked_fraction": .2}
    assert len(a["cadence"]["largest_changes"]) == 16
    assert all(not p.exists() for p in temp)


def test_failed_review_is_not_success(tmp_path, monkeypatch):
    monkeypatch.setattr(cc, "_run", lambda *a, **kw: 1)
    path = tmp_path / "empty.mp4"
    path.touch()
    with pytest.raises(ValueError, match="export check failed"):
        cc._inspect(path, "v003")
