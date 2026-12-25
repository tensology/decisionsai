"""File fact extraction for the shared code graph (Python + TS/JS).

Python uses the stdlib ``ast`` module (exact, fast, no dependency). TS/JS uses
tree-sitter when the language wheels are installed, with a regex fallback that
still yields functions/classes/imports/calls for basic graphs.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

LANG_BY_SUFFIX = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".mts": "typescript",
    ".cts": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
}
DEFAULT_INCLUDE = tuple(LANG_BY_SUFFIX)

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_\-]{1,60}$")
_STOP_STRINGS = {"utf-8", "utf8", "ascii", "true", "false", "none", "null", "text", "json"}


@dataclass
class SymbolFact:
    name: str
    qualified_name: str
    kind: str
    start_line: int
    end_line: int
    signature: str = ""
    doc: str = ""
    parent: str = ""


@dataclass
class CallFact:
    from_q: str
    name: str
    line: int
    kind: str = "call"


@dataclass
class ImportFact:
    module: str
    names: list[str] = field(default_factory=list)
    line: int = 0


@dataclass
class InheritFact:
    from_q: str
    base: str
    line: int


@dataclass
class FileFacts:
    path: str  # relative to workspace root
    lang: str
    sha256: str
    lines: int
    symbols: list[SymbolFact] = field(default_factory=list)
    calls: list[CallFact] = field(default_factory=list)
    imports: list[ImportFact] = field(default_factory=list)
    inherits: list[InheritFact] = field(default_factory=list)
    strings: list[tuple[str, int]] = field(default_factory=list)


def lang_for(path: str | Path) -> str | None:
    return LANG_BY_SUFFIX.get(Path(str(path)).suffix.lower())


def extract_file(path: str, source: str, *, lang: str | None = None, sha256: str = "") -> FileFacts:
    language = lang or lang_for(path) or "unknown"
    facts = FileFacts(path=str(path), lang=language, sha256=sha256, lines=source.count("\n") + 1)
    if language == "python":
        _extract_python(facts, source)
    elif language in {"javascript", "typescript", "tsx"}:
        if not _extract_ts_tree_sitter(facts, source, language):
            _extract_ts_regex(facts, source)
    return facts


# ------------------------------------------------------------------ Python


def _python_enclosing(symbols: list[SymbolFact], line: int) -> str:
    best = ""
    best_span = None
    for sym in symbols:
        if sym.start_line <= line <= sym.end_line:
            span = sym.end_line - sym.start_line
            if best_span is None or span < best_span:
                best, best_span = sym.qualified_name, span
    return best or "<module>"


def _extract_python(facts: FileFacts, source: str) -> None:
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return

    symbols = facts.symbols

    def add_function(node: ast.FunctionDef | ast.AsyncFunctionDef, parent_q: str, kind: str) -> str:
        q = f"{parent_q}.{node.name}" if parent_q else node.name
        try:
            args = ast.unparse(node.args)
        except Exception:
            args = "..."
        returns = f" -> {ast.unparse(node.returns)}" if getattr(node, "returns", None) is not None else ""
        prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
        doc = (ast.get_docstring(node) or "").splitlines()
        symbols.append(
            SymbolFact(
                name=node.name,
                qualified_name=q,
                kind=kind,
                start_line=node.lineno,
                end_line=getattr(node, "end_lineno", node.lineno) or node.lineno,
                signature=f"{prefix} {node.name}({args}){returns}"[:240],
                doc=(doc[0] if doc else "")[:280],
                parent=parent_q,
            )
        )
        return q

    def add_class(node: ast.ClassDef, parent_q: str) -> str:
        q = f"{parent_q}.{node.name}" if parent_q else node.name
        bases = []
        for base in node.bases:
            try:
                bases.append(ast.unparse(base))
            except Exception:
                continue
        doc = (ast.get_docstring(node) or "").splitlines()
        symbols.append(
            SymbolFact(
                name=node.name,
                qualified_name=q,
                kind="class",
                start_line=node.lineno,
                end_line=getattr(node, "end_lineno", node.lineno) or node.lineno,
                signature=f"class {node.name}({', '.join(bases)})"[:240],
                doc=(doc[0] if doc else "")[:280],
                parent=parent_q,
            )
        )
        for base in bases:
            short = base.split(".")[-1].split("[")[0].strip()
            if short:
                facts.inherits.append(InheritFact(from_q=q, base=short, line=node.lineno))
        for child in node.body:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                add_function(child, q, "method")
            elif isinstance(child, ast.ClassDef):
                add_class(child, q)
        return q

    def walk_body(body: list[ast.stmt], parent_q: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                q = add_function(node, parent_q, "method" if "." in parent_q and _is_class_symbol(symbols, parent_q) else "function")
                for child in node.body:
                    if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        walk_body([child], q)
                    elif isinstance(child, ast.ClassDef):
                        add_class(child, q)
            elif isinstance(node, ast.ClassDef):
                add_class(node, parent_q)
            elif isinstance(node, ast.If):
                walk_body(node.body, parent_q)
                walk_body(node.orelse, parent_q)
            elif isinstance(node, ast.Try):
                walk_body(node.body, parent_q)
                for handler in node.handlers:
                    walk_body(handler.body, parent_q)
                walk_body(node.orelse, parent_q)
                walk_body(node.finalbody, parent_q)

    walk_body(tree.body, "")

    # module docstring/first string constant → doc for <module> not needed; scan everything
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                facts.imports.append(ImportFact(module=alias.name, names=[alias.name], line=node.lineno))
        elif isinstance(node, ast.ImportFrom):
            names = [alias.name for alias in node.names]
            module = ("." * int(node.level or 0)) + (node.module or "")
            facts.imports.append(ImportFact(module=module, names=names, line=node.lineno))
        elif isinstance(node, ast.Call):
            func = node.func
            name = ""
            if isinstance(func, ast.Name):
                name = func.id
            elif isinstance(func, ast.Attribute):
                name = func.attr
            from_q = _python_enclosing(symbols, node.lineno)
            if name:
                facts.calls.append(CallFact(from_q=from_q, name=name, line=node.lineno))
            # dynamic dispatch: a dispatcher-like call with an identifier string argument
            if name.lower() in {"dispatch", "route", "apply", "execute", "invoke", "handle", "emit",
                                "trigger", "call", "getattr", "setattr", "hasattr"} or "dispatch" in name.lower():
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and _IDENT_RE.match(arg.value.strip()):
                        facts.calls.append(CallFact(from_q=from_q, name=arg.value.strip(), line=node.lineno,
                                                    kind="dynamic"))
            # dynamic dispatch: getattr(obj, "name") / operator.attrgetter("name")
            if name in {"getattr", "setattr", "hasattr"} and len(node.args) >= 2:
                arg = node.args[1]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and _IDENT_RE.match(arg.value):
                    facts.calls.append(CallFact(from_q=from_q, name=arg.value, line=node.lineno, kind="dynamic"))
                    facts.strings.append((arg.value, node.lineno))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            text = node.value.strip()
            if text and len(text) <= 64 and _IDENT_RE.match(text) and text.lower() not in _STOP_STRINGS:
                facts.strings.append((text, getattr(node, "lineno", 0)))


def _is_class_symbol(symbols: list[SymbolFact], q: str) -> bool:
    for sym in symbols:
        if sym.qualified_name == q:
            return sym.kind == "class"
    return False


# ------------------------------------------------------------------ TS / JS


def _tree_sitter_language(language: str):
    try:
        from tree_sitter import Language
    except Exception:
        return None
    try:
        if language == "javascript":
            import tree_sitter_javascript as mod

            return Language(mod.language())
        import tree_sitter_typescript as mod

        if language == "tsx":
            return Language(mod.language_tsx())
        return Language(mod.language_typescript())
    except Exception:
        return None


def _node_text(node: Any, source_bytes: bytes) -> str:
    try:
        return source_bytes[node.start_byte:node.end_byte].decode("utf-8", errors="replace")
    except Exception:
        return ""


def _extract_ts_tree_sitter(facts: FileFacts, source: str, language: str) -> bool:
    lang = _tree_sitter_language(language)
    if lang is None:
        return False
    try:
        from tree_sitter import Parser

        parser = Parser(lang)
        source_bytes = source.encode("utf-8")
        tree = parser.parse(source_bytes)
    except Exception:
        return False

    symbols: list[SymbolFact] = facts.symbols

    def add_symbol(node, name: str, kind: str, parent_q: str = "") -> str:
        q = f"{parent_q}.{name}" if parent_q else name
        start = node.start_point[0] + 1
        end = node.end_point[0] + 1
        first_line = source.splitlines()[start - 1] if 0 < start <= len(source.splitlines()) else ""
        symbols.append(
            SymbolFact(
                name=name,
                qualified_name=q,
                kind=kind,
                start_line=start,
                end_line=end,
                signature=first_line.strip()[:200],
                doc="",
                parent=parent_q,
            )
        )
        return q

    def visit(node, scope_q: str = "", class_q: str = "") -> None:
        kind = node.type
        child_scope = scope_q
        if kind == "function_declaration":
            name = _node_text(node.child_by_field_name("name"), source_bytes) if node.child_by_field_name("name") else ""
            if name:
                child_scope = add_symbol(node, name, "function", scope_q)
        elif kind == "class_declaration" or kind == "class":
            name_node = node.child_by_field_name("name")
            name = _node_text(name_node, source_bytes) if name_node else ""
            if name:
                child_scope = add_symbol(node, name, "class", scope_q)
                class_q = child_scope
                heritage = None
                for c in node.children:
                    if c.type == "class_heritage":
                        heritage = c
                        break
                if heritage is not None:
                    for c in heritage.children:
                        if c.type == "extends_clause":
                            value = c.child_by_field_name("value")
                            base = _node_text(value, source_bytes) if value else ""
                            base = base.split(".")[-1].split("<")[0].strip()
                            if base:
                                facts.inherits.append(InheritFact(from_q=child_scope, base=base, line=node.start_point[0] + 1))
        elif kind == "method_definition":
            name_node = node.child_by_field_name("name")
            name = _node_text(name_node, source_bytes) if name_node else ""
            if name and class_q:
                child_scope = add_symbol(node, name, "method", class_q)
        elif kind == "variable_declarator":
            name_node = node.child_by_field_name("name")
            value_node = node.child_by_field_name("value")
            name = _node_text(name_node, source_bytes) if name_node and name_node.type == "identifier" else ""
            if name and value_node is not None and value_node.type in {
                "arrow_function", "function_expression", "function", "generator_function"
            }:
                child_scope = add_symbol(node, name, "function", scope_q)
        elif kind == "interface_declaration" or kind == "type_alias_declaration" or kind == "enum_declaration":
            name_node = node.child_by_field_name("name")
            name = _node_text(name_node, source_bytes) if name_node else ""
            if name:
                symbol_kind = {"interface_declaration": "interface", "type_alias_declaration": "type",
                               "enum_declaration": "enum"}[kind]
                add_symbol(node, name, symbol_kind, scope_q)
        elif kind == "import_statement":
            src_node = node.child_by_field_name("source")
            module = _node_text(src_node, source_bytes).strip("\"'") if src_node else ""
            names: list[str] = []
            for child in node.children:
                if child.type in {"named_imports", "import_clause"}:
                    for sub in child.children:
                        if sub.type == "import_specifier":
                            n = sub.child_by_field_name("name")
                            if n:
                                names.append(_node_text(n, source_bytes))
                        elif sub.type == "identifier":
                            names.append(_node_text(sub, source_bytes))
            if module:
                facts.imports.append(ImportFact(module=module, names=names, line=node.start_point[0] + 1))
        elif kind == "call_expression":
            fn = node.child_by_field_name("function")
            name = ""
            if fn is not None:
                if fn.type == "identifier":
                    name = _node_text(fn, source_bytes)
                elif fn.type == "member_expression":
                    prop = fn.child_by_field_name("property")
                    name = _node_text(prop, source_bytes) if prop else ""
            if name:
                line = node.start_point[0] + 1
                from_q = _python_enclosing(symbols, line)
                facts.calls.append(CallFact(from_q=from_q, name=name, line=line))
        elif kind == "string_fragment":
            text = _node_text(node, source_bytes).strip()
            if text and len(text) <= 64 and _IDENT_RE.match(text) and text.lower() not in _STOP_STRINGS:
                facts.strings.append((text, node.start_point[0] + 1))
        for child in node.children:
            visit(child, child_scope, class_q)

    visit(tree.root_node)
    facts.strings = facts.strings[:200]
    return True


_TS_FUNCTION_RE = re.compile(r"^\s*(?:export\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\s*\(", re.M)
_TS_CLASS_RE = re.compile(r"^\s*(?:export\s+)?class\s+([A-Za-z_$][\w$]*)(?:\s+extends\s+([A-Za-z_$][\w$]*))?", re.M)
_TS_ARROW_RE = re.compile(r"^\s*(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?\([^)]*\)\s*=>", re.M)
_TS_METHOD_RE = re.compile(r"^\s{2,}(?:async\s+)?([A-Za-z_$][\w$]*)\s*\([^)]*\)\s*\{", re.M)
_TS_IMPORT_RE = re.compile(r"""import\s+(?:[^'"\n]+\s+from\s+)?["']([^"']+)["']""")
_TS_CALL_RE = re.compile(r"([A-Za-z_$][\w$]*)\s*\(")


def _extract_ts_regex(facts: FileFacts, source: str) -> None:
    lines = source.splitlines()
    for match in _TS_FUNCTION_RE.finditer(source):
        line = source[: match.start()].count("\n") + 1
        facts.symbols.append(SymbolFact(match.group(1), match.group(1), "function", line, line, signature=match.group(0).strip()))
    for match in _TS_CLASS_RE.finditer(source):
        line = source[: match.start()].count("\n") + 1
        facts.symbols.append(SymbolFact(match.group(1), match.group(1), "class", line, line, signature=match.group(0).strip()))
        if match.group(2):
            facts.inherits.append(InheritFact(match.group(1), match.group(2), line))
    for match in _TS_ARROW_RE.finditer(source):
        line = source[: match.start()].count("\n") + 1
        facts.symbols.append(SymbolFact(match.group(1), match.group(1), "function", line, line, signature=match.group(0).strip()))
    for match in _TS_IMPORT_RE.finditer(source):
        line = source[: match.start()].count("\n") + 1
        facts.imports.append(ImportFact(match.group(1), [], line))
    for line_no, text in enumerate(lines, start=1):
        for match in _TS_CALL_RE.finditer(text):
            name = match.group(1)
            if name in {"if", "for", "while", "switch", "catch", "function", "return"}:
                continue
            from_q = _python_enclosing(facts.symbols, line_no)
            facts.calls.append(CallFact(from_q=from_q, name=name, line=line_no))
    facts.symbols.sort(key=lambda s: (s.start_line, s.name))
    facts.strings = facts.strings[:200]
