"""PF-5.1 impacted-test routing from the Python import graph plus changed-path references."""
from __future__ import annotations

import ast
import warnings
from collections import deque
from pathlib import Path
from typing import Any

_SCAN_DIRS = ("distr", "scripts", "tests")


def _iter_py_files(root: Path, subdirs: tuple[str, ...] = _SCAN_DIRS) -> list[Path]:
    files: list[Path] = []
    for subdir in subdirs:
        base = root / subdir
        if not base.is_dir():
            continue
        for path in sorted(base.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            files.append(path)
    return files


def module_name_for(path: Path | str, root: Path | str = ".") -> str:
    target = Path(path).resolve()
    base = Path(root).resolve()
    try:
        relative = target.relative_to(base)
    except ValueError:
        relative = Path(path)
    parts = list(relative.with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(part for part in parts if part not in {"", "."})


def _relative_candidates(current_module: str, path: Path, node: ast.ImportFrom) -> list[str]:
    names = [alias.name for alias in node.names if alias.name != "*"]
    if node.level:
        package = current_module if path.name == "__init__.py" else current_module.rsplit(".", 1)[0]
        parts = package.split(".") if package else []
        up = int(node.level) - 1
        if up > len(parts):
            return []
        base_parts = parts[: len(parts) - up] if up else parts
        module_parts = list(base_parts)
        if node.module:
            module_parts.extend(node.module.split("."))
        base = ".".join(part for part in module_parts if part)
    else:
        base = str(node.module or "")
    candidates = [base] if base else []
    for name in names:
        if base:
            candidates.append(f"{base}.{name}")
        else:
            candidates.append(name)
    return [candidate for candidate in candidates if candidate]


def _import_sets_for(path: Path, module: str) -> tuple[set[str], set[str]]:
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(source)
    except (OSError, SyntaxError):
        return set(), set()
    top: set[str] = set()
    all_imports: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                all_imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            all_imports.update(_relative_candidates(module, path, node))
    # Only module-level imports execute at import time; nested imports are lazy.
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                top.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            top.update(_relative_candidates(module, path, node))
    return top, all_imports


def build_dependency_graph(root: Path | str = ".", *, include_tests: bool = True) -> dict[str, Any]:
    base = Path(root).resolve()
    subdirs = _SCAN_DIRS if include_tests else ("distr", "scripts")
    files = _iter_py_files(base, subdirs)
    path_modules: dict[str, str] = {}
    module_paths: dict[str, str] = {}
    module_files: dict[str, Path] = {}
    for path in files:
        module = module_name_for(path, base)
        relative = str(path.relative_to(base)).replace("\\", "/")
        if not module:
            continue
        path_modules[relative] = module
        module_paths[module] = relative
        module_files[module] = path
    dependencies: dict[str, set[str]] = {}
    lazy_reverse: dict[str, set[str]] = {module: set() for module in module_paths}
    for module, path in module_files.items():
        top_imports, all_imports = _import_sets_for(path, module)
        top_deps = {candidate for candidate in top_imports if candidate in module_paths}
        dependencies[module] = top_deps
        for candidate in all_imports:
            if candidate in module_paths and candidate not in top_deps:
                lazy_reverse.setdefault(candidate, set()).add(module)
    reverse: dict[str, set[str]] = {module: set() for module in module_paths}
    for module, deps in dependencies.items():
        for dep in deps:
            reverse.setdefault(dep, set()).add(module)
    return {
        "root": str(base),
        "path_modules": path_modules,
        "module_paths": module_paths,
        "module_files": module_files,
        "dependencies": dependencies,
        "reverse": reverse,
        "lazy_reverse": lazy_reverse,
    }


def _is_test_path(relative: str) -> bool:
    path = Path(str(relative))
    name = path.name
    return path.suffix == ".py" and (name.startswith("test_") or name.endswith("_test.py"))


def _normalize_changed(changed_files: list[str] | tuple[str, ...], root: Path) -> list[str]:
    normalized: list[str] = []
    for value in changed_files:
        if not value:
            continue
        path = Path(str(value))
        if path.is_absolute():
            try:
                path = path.resolve().relative_to(root)
            except ValueError:
                pass
        text = str(path).replace("\\", "/").lstrip("./")
        if text and text not in normalized:
            normalized.append(text)
    return normalized


def _text_referencing_paths(
    graph: dict[str, Any],
    changed_rel: str,
    *,
    tests_only: bool = False,
) -> tuple[set[str], set[str]]:
    """Return (modules, test_paths) whose source literally references a changed path/basename."""
    modules: set[str] = set()
    tests: set[str] = set()
    basename = Path(changed_rel).name
    parent = Path(changed_rel).parent
    needles = {changed_rel}
    if len(basename) >= 4:
        needles.add(basename)
    if str(parent) not in {"", "."} and len(str(parent)) >= 5:
        needles.add(str(parent))
    for module, relative in graph["module_paths"].items():
        is_test = _is_test_path(relative)
        if tests_only and not is_test:
            continue
        path = graph["module_files"][module]
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if any(needle and needle in text for needle in needles):
            if is_test:
                tests.add(relative)
            if not tests_only:
                modules.add(module)
    return modules, tests


def impacted_tests(
    changed_files: list[str] | tuple[str, ...],
    root: Path | str = ".",
    *,
    tests_root: str = "tests",
    graph: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Select test files transitively dependent on changed distr/scripts modules or changed tests/static/docs."""
    base = Path(root).resolve()
    changed = _normalize_changed(changed_files, base)
    graph = graph or build_dependency_graph(base)
    module_paths = graph["module_paths"]
    path_modules = graph["path_modules"]
    reverse = graph["reverse"]
    seeds: set[str] = set()
    direct_tests: set[str] = set()
    reasons: dict[str, list[str]] = {}

    def note(test_path: str, reason: str) -> None:
        reasons.setdefault(test_path, [])
        if reason not in reasons[test_path]:
            reasons[test_path].append(reason)

    for relative in changed:
        tests_prefix = f"{tests_root.rstrip('/')}/"
        if relative.startswith(tests_prefix) and _is_test_path(relative):
            direct_tests.add(relative)
            note(relative, "changed test file")
        if relative in path_modules:
            module = path_modules[relative]
            if module_paths[module].startswith(tests_prefix):
                if _is_test_path(module_paths[module]):
                    direct_tests.add(module_paths[module])
                    note(module_paths[module], f"changed test module {module}")
                else:
                    seeds.add(module)
            else:
                seeds.add(module)
        elif relative.endswith(".py"):
            candidate = relative[:-3].replace("/", ".")
            if candidate in module_paths and not candidate.startswith(f"{tests_root.rstrip('/')}."):
                seeds.add(candidate)
            else:
                referenced_modules, referenced_tests = _text_referencing_paths(graph, relative)
                seeds.update(referenced_modules)
                for test_path in referenced_tests:
                    direct_tests.add(test_path)
                    note(test_path, f"references changed file {relative}")
        else:
            referenced_modules, referenced_tests = _text_referencing_paths(graph, relative)
            seeds.update(referenced_modules)
            for test_path in referenced_tests:
                direct_tests.add(test_path)
                note(test_path, f"references changed file {relative}")

    closure: set[str] = set()
    lazy_reverse = graph.get("lazy_reverse") or {}
    frontier = set(seeds)
    # Include direct lazy importers of changed modules (e.g. route modules imported
    # inside register_routes) without traversing lazy chains transitively.
    for seed in list(seeds):
        frontier.update(lazy_reverse.get(seed, set()))
    queue: deque[str] = deque(sorted(frontier))
    while queue:
        module = queue.popleft()
        if module in closure:
            continue
        closure.add(module)
        for dependent in reverse.get(module, set()):
            if dependent not in closure:
                queue.append(dependent)
    prefix = tests_root.rstrip("/") + "/"
    for module in closure:
        relative = module_paths.get(module)
        if relative and relative.startswith(prefix) and _is_test_path(relative):
            direct_tests.add(relative)
            note(relative, f"imports changed dependency {module}")
    if any(Path(item).name == "conftest.py" for item in changed):
        for module, relative in module_paths.items():
            if relative.startswith(prefix) and _is_test_path(relative):
                direct_tests.add(relative)
                note(relative, "conftest changed")
    # If a changed module has no graph-matched test, fall back to filename-stem references.
    if not direct_tests:
        for relative in changed:
            stem = Path(relative).stem
            if len(stem) < 4:
                continue
            _, referenced_tests = _text_referencing_paths(graph, stem, tests_only=True)
            direct_tests.update(referenced_tests)
            for test_path in referenced_tests:
                note(test_path, f"references changed stem {stem}")
    ordered_tests = sorted(direct_tests)
    return {
        "changed_files": changed,
        "seeds": sorted(closure),
        "tests": ordered_tests,
        "count": len(ordered_tests),
        "reasons": {test: reasons.get(test, []) for test in ordered_tests},
    }
