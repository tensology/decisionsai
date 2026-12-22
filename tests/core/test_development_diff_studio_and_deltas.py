"""Wave 1 tests: semantic diff language hints, single-hunk revert, and review comments."""
from __future__ import annotations

import subprocess
from types import SimpleNamespace

from distr.core.workflow.development_harness import git_changes


def test_structured_diff_files_adds_language_hint():
    diff = (
        "diff --git a/app/service.py b/app/service.py\n"
        "--- a/app/service.py\n"
        "+++ b/app/service.py\n"
        "@@ -1,2 +1,2 @@\n"
        "-def greet(name):\n"
        "+def greet(user_name):\n"
        "     return name\n"
    )
    files = git_changes._structured_diff_files(
        diff,
        [{"path": "app/service.py", "status": "M", "additions": 1, "deletions": 1}],
    )
    assert len(files) == 1
    assert files[0]["language"] == "python"
    assert len(files[0]["hunks"]) == 1
    kinds = [line["kind"] for line in files[0]["hunks"][0]["lines"]]
    assert kinds == ["deletion", "addition", "context"]


def test_revert_development_hunk_reverts_only_selected_hunk(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True)

    target = repo / "sample.py"
    original_lines = [f"line_{i} = {i}" for i in range(1, 26)]
    target.write_text("\n".join(original_lines) + "\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "sample.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial"], check=True, capture_output=True)

    # Modify two separated hunks: line 2 and line 23
    modified = list(original_lines)
    modified[1] = "line_2 = 200  # hunk 0"
    modified[22] = "line_23 = 2300  # hunk 1"
    target.write_text("\n".join(modified) + "\n", encoding="utf-8")

    fake_project = SimpleNamespace(folder_location=str(repo))
    fake_metadata = {
        "execution": {
            "changes": {
                "files": [{"path": "sample.py", "status": "M", "additions": 2, "deletions": 2, "reversible": True}],
                "additions": 2,
                "deletions": 2,
                "reversible": True,
                "undone": False,
            }
        }
    }
    fake_dh = SimpleNamespace(
        _project_and_scope=lambda chat_id: (fake_project, fake_metadata, None, None),
        _structured_diff_files=git_changes._structured_diff_files,
    )
    monkeypatch.setattr(git_changes, "_dh", lambda: fake_dh)

    result = git_changes.revert_development_hunk(99, "sample.py", hunk_index=0)
    assert result["ok"] is True
    after_lines = target.read_text(encoding="utf-8").splitlines()
    # Hunk 0 reverted back to original; hunk 1 preserved
    assert after_lines[1] == "line_2 = 2"
    assert after_lines[22] == "line_23 = 2300  # hunk 1"
    assert len(result["review"]["review_files"][0]["hunks"]) == 1
