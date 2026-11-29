import json
import os
import subprocess
import sys

from distr.core.workspace_memory import paths
from distr.core.workspace_memory.lifecycle import hook_remove_workspace


def test_standalone_test_mode_uses_only_its_own_workspace_memory(tmp_path):
    db_dir = tmp_path / "db"
    env = {**os.environ, "DECISIONS_TEST_MODE": "1", "DECISIONS_DB_DIR": str(db_dir)}
    env.pop("DECISIONS_MEMPALACE_MEMORY_BACKEND", None)
    subprocess.run(
        [sys.executable, "-c", """
from pathlib import Path
from distr.core.workspace_memory.paths import workspaces_root
from distr.core.workspace_memory.pickup_handoff import append_ledger
from distr.core.mempalace.flags import is_mempalace_memory_backend_enabled
import os

expected = Path(os.environ["DECISIONS_DB_DIR"]).resolve() / "workspaces"
assert workspaces_root() == expected
assert not is_mempalace_memory_backend_enabled({"mempalace_memory_backend": True})
append_ledger("tickets", 41, event_type="replay", message="Isolated replay evidence.")
"""],
        env=env, check=True, capture_output=True, text=True, timeout=10,
    )
    ledger = db_dir / "workspaces/tickets/41/memory/ledger.jsonl"
    assert json.loads(ledger.read_text())["message"] == "Isolated replay evidence."


def test_deleted_entity_memory_cannot_leak_into_reused_id(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "WORKSPACES_ROOT", tmp_path / "workspaces")
    stale = paths.companion_root("tickets", 41)
    stale.mkdir(parents=True)
    (stale / "handoff.md").write_text("private context from deleted ticket")

    assert hook_remove_workspace("tickets", 41) is True
    assert not stale.exists()

    recreated = paths.companion_root("tickets", 41)
    recreated.mkdir(parents=True)
    assert not (recreated / "handoff.md").exists()


def test_workspace_removal_is_scoped_to_exact_entity(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "WORKSPACES_ROOT", tmp_path / "workspaces")
    target = paths.companion_root("workflows", 7)
    sibling = paths.companion_root("workflows", 8)
    target.mkdir(parents=True)
    sibling.mkdir(parents=True)
    (target / "memory.txt").write_text("remove")
    (sibling / "memory.txt").write_text("preserve")

    assert hook_remove_workspace("workflows", 7) is True
    assert not target.exists()
    assert (sibling / "memory.txt").read_text() == "preserve"
