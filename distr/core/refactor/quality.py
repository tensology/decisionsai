"""Static quality/complexity metrics and safe Tier-1 unused-import cleanup."""
from __future__ import annotations

import ast
import warnings
import io
import re
import tokenize
from pathlib import Path
from typing import Any

_BRANCH_NODES = (ast.If, ast.For, ast.AsyncFor, ast.While, ast.IfExp, ast.ExceptHandler, ast.With, ast.AsyncWith, ast.Match)
_FLAG_RE = re.compile(r"(?:\b[A-Z][A-Z0-9_]*_ENABLED\b|\bDECISIONS_[A-Z0-9_]+\b|\b[a-z][a-z0-9_]*_enabled\b)")
_JS_BRANCH_RE = re.compile(r"\b(?:if|for|while|case|catch)\s*\(|\?|&&|\|\|")


def _flag_references(source: str) -> int:
    return len(_FLAG_RE.findall(source or ""))


def _python_metrics(source: str) -> dict[str, Any]:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(source)
    except SyntaxError:
        return {
            "lines": len(source.splitlines()),
            "branches": 0,
            "functions": 0,
            "imports": 0,
            "flag_references": _flag_references(source),
            "duplicate_symbols": [],
            "unused_imports": [],
        }
    branches = 0
    for node in ast.walk(tree):
        if isinstance(node, _BRANCH_NODES):
            branches += 1
        elif isinstance(node, ast.BoolOp):
            branches += max(0, len(node.values) - 1)
    functions = sum(isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) for node in ast.walk(tree))
    imports = sum(isinstance(node, (ast.Import, ast.ImportFrom)) for node in ast.walk(tree))
    names: dict[str, int] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names[node.name] = names.get(node.name, 0) + 1
    duplicates = sorted(name for name, count in names.items() if count > 1)
    return {
        "lines": len(source.splitlines()),
        "branches": branches,
        "functions": functions,
        "imports": imports,
        "flag_references": _flag_references(source),
        "duplicate_symbols": duplicates,
        "unused_imports": unused_imports(source),
    }


def analyze_source(source: str, path: str = "") -> dict[str, Any]:
    """Return deterministic complexity/quality metrics for Python or simple JS source."""
    suffix = Path(str(path)).suffix.lower()
    if suffix in {".js", ".mjs", ".cjs", ".ts", ".jsx", ".tsx"}:
        lines = str(source or "").splitlines()
        return {
            "path": str(path),
            "lines": len(lines),
            "branches": len(_JS_BRANCH_RE.findall(str(source or ""))),
            "functions": len(re.findall(r"\bfunction\s+[A-Za-z_$]|=>", str(source or ""))),
            "imports": len(re.findall(r"(?m)^\s*import\s", str(source or ""))),
            "flag_references": _flag_references(source),
            "duplicate_symbols": [],
            "unused_imports": [],
        }
    metrics = _python_metrics(str(source or ""))
    return {"path": str(path), **metrics}


def analyze_file(path: str | Path) -> dict[str, Any]:
    target = Path(path)
    return analyze_source(target.read_text(encoding="utf-8", errors="replace"), str(target))


def _all_strings(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            if any(isinstance(target, ast.Name) and target.id == "__all__" for target in node.targets):
                try:
                    value = ast.literal_eval(node.value)
                except Exception:
                    value = []
                if isinstance(value, (list, tuple, set)):
                    names.update(str(item) for item in value if isinstance(item, str))
    return names


def _names_outside_imports(source: str, tree: ast.AST) -> set[str]:
    """Conservative usage scan: every NAME token or string literal outside import statements counts as usage."""
    import_ranges: list[tuple[int, int]] = []
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            import_ranges.append((int(node.lineno), int(getattr(node, "end_lineno", node.lineno))))
    used: set[str] = set()
    try:
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type == tokenize.NAME:
                line = int(token.start[0])
                if any(start <= line <= end for start, end in import_ranges):
                    continue
                used.add(token.string)
            elif token.type == tokenize.STRING:
                line = int(token.start[0])
                if any(start <= line <= end for start, end in import_ranges):
                    continue
                for word in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", token.string):
                    used.add(word)
    except (tokenize.TokenError, IndentationError):
        pass
    used.update(_all_strings(tree))
    return used


def unused_imports(source: str) -> list[dict[str, Any]]:
    """List top-level imported names that are not referenced anywhere else in the file."""
    text = str(source or "")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(text)
    except SyntaxError:
        return []
    used = _names_outside_imports(text, tree)
    found: list[dict[str, Any]] = []
    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".", 1)[0]
                if bound not in used:
                    found.append({
                        "name": bound,
                        "line": int(node.lineno),
                        "end_line": int(getattr(node, "end_lineno", node.lineno)),
                        "kind": "import",
                        "module": alias.name,
                        "statement": ast.get_source_segment(text, node) or "",
                    })
        elif isinstance(node, ast.ImportFrom):
            if node.module == "__future__":
                continue
            if any(alias.name == "*" for alias in node.names):
                continue
            for alias in node.names:
                bound = alias.asname or alias.name
                if bound not in used:
                    found.append({
                        "name": bound,
                        "line": int(node.lineno),
                        "end_line": int(getattr(node, "end_lineno", node.lineno)),
                        "kind": "from",
                        "module": ("." * int(node.level or 0)) + str(node.module or ""),
                        "statement": (ast.get_source_segment(text, node) or "").strip(),
                    })
    return found


def duplicate_symbols(source: str) -> list[str]:
    """Return duplicate top-level function/class names (duplicate regression signal)."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(str(source or ""))
    except SyntaxError:
        return []
    names: dict[str, int] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names[node.name] = names.get(node.name, 0) + 1
    return sorted(name for name, count in names.items() if count > 1)


def _alias_source(alias: ast.alias) -> str:
    return alias.name if not alias.asname else f"{alias.name} as {alias.asname}"


def apply_unused_import_fixes(source: str, *, only_simple: bool = True) -> dict[str, Any]:
    """Remove unused top-level imports. Multi-line partial from-imports are skipped unless only_simple=False."""
    text = str(source or "")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", SyntaxWarning)
            tree = ast.parse(text)
    except SyntaxError:
        return {"source": text, "removed": [], "skipped": [], "changed": False}
    unused = unused_imports(text)
    if not unused:
        return {"source": text, "removed": [], "skipped": [], "changed": False}
    unused_names = {str(item["name"]) for item in unused}
    lines = text.splitlines(keepends=True)
    edits: list[tuple[int, int, str]] = []  # 1-indexed inclusive start/end -> replacement lines
    skipped: list[dict[str, Any]] = []
    for node in tree.body:
        if not isinstance(node, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(node, ast.ImportFrom) and (node.module == "__future__" or any(a.name == "*" for a in node.names)):
            continue
        bound: list[tuple[ast.alias, str]] = []
        for alias in node.names:
            if isinstance(node, ast.Import):
                name = alias.asname or alias.name.split(".", 1)[0]
            else:
                name = alias.asname or alias.name
            bound.append((alias, name))
        removed = [name for _, name in bound if name in unused_names]
        if not removed:
            continue
        kept = [alias for alias, name in bound if name not in unused_names]
        start = int(node.lineno)
        end = int(getattr(node, "end_lineno", node.lineno))
        if not kept:
            edits.append((start, end, ""))
            continue
        if end != start or (only_simple and isinstance(node, ast.ImportFrom) and len(node.names) > 1):
            skipped.append({"names": removed, "line": start, "reason": "partial_multiline_import"})
            continue
        if isinstance(node, ast.Import):
            replacement = "import " + ", ".join(_alias_source(alias) for alias in kept) + "\n"
        else:
            prefix = "from " + ("." * int(node.level or 0)) + str(node.module or "") + " import "
            replacement = prefix + ", ".join(_alias_source(alias) for alias in kept) + "\n"
        edits.append((start, end, replacement))
    if not edits:
        return {"source": text, "removed": [], "skipped": skipped, "changed": False}
    removed_names: list[str] = []
    for start, end, replacement in sorted(edits, key=lambda item: item[0], reverse=True):
        original_lines = lines[start - 1:end]
        removed_names.extend(
            str(item["name"]) for item in unused
            if start <= int(item["line"]) <= end
        )
        if replacement:
            lines[start - 1:end] = [replacement]
        else:
            lines[start - 1:end] = []
    new_source = "".join(lines)
    if new_source.endswith("\n") is False and text.endswith("\n"):
        new_source += "\n"
    return {
        "source": new_source,
        "removed": sorted(set(removed_names)),
        "skipped": skipped,
        "changed": bool(edits),
    }


def complexity_delta(base_sources: dict[str, str], head_sources: dict[str, str]) -> dict[str, Any]:
    """Compare per-file complexity between a base snapshot and head sources."""
    files: dict[str, dict[str, Any]] = {}
    totals = {
        "added_complexity_lines": 0,
        "removed_complexity_lines": 0,
        "net_lines_growth": 0,
        "net_branch_growth": 0,
        "net_function_growth": 0,
        "net_import_growth": 0,
        "net_flag_growth": 0,
    }
    all_paths = sorted(set(base_sources) | set(head_sources))
    for path in all_paths:
        before = analyze_source(base_sources.get(path, ""), path)
        after = analyze_source(head_sources.get(path, ""), path)
        delta = {
            "lines": int(after["lines"]) - int(before["lines"]),
            "branches": int(after["branches"]) - int(before["branches"]),
            "functions": int(after["functions"]) - int(before["functions"]),
            "imports": int(after["imports"]) - int(before["imports"]),
            "flag_references": int(after["flag_references"]) - int(before["flag_references"]),
        }
        files[path] = {"before": before, "after": after, "delta": delta}
        totals["net_lines_growth"] += delta["lines"]
        totals["net_branch_growth"] += delta["branches"]
        totals["net_function_growth"] += delta["functions"]
        totals["net_import_growth"] += delta["imports"]
        totals["net_flag_growth"] += delta["flag_references"]
        if delta["lines"] > 0:
            totals["added_complexity_lines"] += delta["lines"]
        elif delta["lines"] < 0:
            totals["removed_complexity_lines"] += abs(delta["lines"])
    return {"files": files, "totals": totals}
