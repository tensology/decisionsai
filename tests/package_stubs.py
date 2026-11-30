"""Import-safe package shells for route tests that do not need the GUI server."""
import importlib
import sys
import types
from pathlib import Path


def stub_package(name: str, path: Path) -> None:
    parent_name, _, child_name = name.rpartition(".")
    parent = importlib.import_module(parent_name)
    if name not in sys.modules:
        module = types.ModuleType(name)
        module.__path__ = [str(path)]
        module.__package__ = name
        sys.modules[name] = module
    # Python imports and pytest's dotted monkeypatch targets both need this binding.
    setattr(parent, child_name, sys.modules[name])
