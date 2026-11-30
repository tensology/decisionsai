import sys
import types

import pytest

from tests.package_stubs import stub_package


@pytest.mark.parametrize("already_loaded", [False, True])
def test_stub_package_preserves_import_parent_binding(tmp_path, monkeypatch, already_loaded):
    parent = types.ModuleType("fixture_package")
    parent.__path__ = [str(tmp_path)]
    monkeypatch.setitem(sys.modules, "fixture_package", parent)
    child = types.ModuleType("fixture_package.routes")
    if already_loaded:
        monkeypatch.setitem(sys.modules, "fixture_package.routes", child)
    else:
        monkeypatch.delitem(sys.modules, "fixture_package.routes", raising=False)

    stub_package("fixture_package.routes", tmp_path / "routes")

    assert parent.routes is sys.modules["fixture_package.routes"]
    if already_loaded:
        assert parent.routes is child
    else:
        assert parent.routes.__path__ == [str(tmp_path / "routes")]
