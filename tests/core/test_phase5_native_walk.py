"""Phase 5 tests: Rust decisions_native walk_source_files parity with Python fallback."""

from __future__ import annotations

from pathlib import Path

from distr.core.planning import project_scan as ps


def test_rust_walker_matches_python_walker_exactly(tmp_path: Path):
    # Build a realistic mini-repo with skipped dirs, hidden files, .app bundle, vendor marker, and symlinks
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "main.py").write_text("print(1)\n")
    (tmp_path / "src" / "app.ts").write_text("export {}\n")
    (tmp_path / "src" / ".hidden.py").write_text("secret\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "pkg.js").write_text("x\n")
    (tmp_path / "Demo.app").mkdir()
    (tmp_path / "Demo.app" / "Info.plist").write_text("x\n")
    (tmp_path / "installer" / "release").mkdir(parents=True)
    (tmp_path / "installer" / "release" / "out.py").write_text("x\n")
    (tmp_path / "vendored_pack").mkdir()
    (tmp_path / "vendored_pack" / ".decisions-vendor.json").write_text("{}\n")
    (tmp_path / "vendored_pack" / "ignored.py").write_text("x\n")
    (tmp_path / "src" / "link.py").symlink_to(tmp_path / "src" / "main.py")

    py_all = list(ps._source_files_python(tmp_path))
    rust_all = ps._native_walk_source_files(tmp_path)

    assert rust_all is not None, "decisions_native.walk_source_files should be compiled and installed"
    assert rust_all == py_all
    assert [p.name for p in rust_all] == ["app.ts", "main.py"]

    # Suffix filter + limit parity
    assert ps._iter_suffix(tmp_path, (".py",), limit=10) == [tmp_path / "src" / "main.py"]
    assert ps._iter_files(tmp_path, ("app.ts",), limit=10) == [tmp_path / "src" / "app.ts"]
