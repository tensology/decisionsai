import asyncio
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

from distr.core.agent.tools.files import file_operations


def test_find_returns_only_literal_filename_matches_under_the_requested_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(file_operations, "sys", SimpleNamespace(platform="linux"))
    folder = tmp_path / "directory"
    folder.mkdir()
    wanted = folder / "Music [Theory].pdf"
    wanted.touch()
    (folder / "Music T.pdf").touch()
    (tmp_path / "Music [Theory].pdf").touch()

    result = asyncio.run(file_operations.FileOperationsTool().ainvoke({
        "operation": "find", "path": str(folder), "filename": "Music [Theory]",
    }))

    assert result.splitlines() == [f"Matches in {folder}:", str(wanted)]


def test_find_bounds_the_index_and_fallback_and_reports_an_incomplete_search(tmp_path, monkeypatch):
    monkeypatch.setattr(file_operations, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(file_operations.shutil, "which", lambda _: "/usr/bin/find")
    run = Mock(side_effect=[
        subprocess.TimeoutExpired("/usr/bin/mdfind", 15),
        subprocess.CompletedProcess("/usr/bin/find", 0, stdout="", stderr=""),
    ])
    monkeypatch.setattr(file_operations.subprocess, "run", run)

    result = file_operations.FileOperationsTool().invoke({
        "operation": "find", "path": str(tmp_path), "filename": "Music Theory",
    })

    assert f"The search of {tmp_path} was incomplete" in result
    assert run.call_count == 2
    index, fallback = run.call_args_list
    assert index.args[0] == ["/usr/bin/mdfind", "-0", "-onlyin", str(tmp_path), "-name", "Music Theory"]
    assert fallback.args[0] == ["/usr/bin/find", str(tmp_path), "-xdev", "-type", "f", "-iname", "*Music Theory*", "-print0"]
    assert index.kwargs["timeout"] == fallback.kwargs["timeout"] == 15


def test_find_requires_a_specific_folder_and_filename(monkeypatch):
    run = Mock()
    monkeypatch.setattr(file_operations.subprocess, "run", run)
    tool = file_operations.FileOperationsTool()

    assert "particular folder" in tool.invoke({"operation": "find", "path": "/", "filename": "Music Theory"})
    assert "Specify a filename" in tool.invoke({"operation": "find", "path": "/Volumes"})
    run.assert_not_called()
