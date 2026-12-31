#!/usr/bin/env python3
"""Stage 1 & Stage 5 Cross-Language Reachability, Dead-Code & Anti-Bloat Ratchet.

Spans Python AST imports, Jinja templates, static JS assets, and god-file LOC
ceilings across DecisionsAI (`distr/`).

CLI contract (DecisionsAI standard):
  --json            Emit one JSON object on stdout
  --write-baseline  Write current counts as the ratchet ceiling
  --ratchet-check   Exit 1 if any bloat metric regressed above baseline
  Exit codes: 0 = ok, 1 = ratchet violation / findings, 2 = usage error.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
DISTR_DIR = REPO_ROOT / "distr"
TEMPLATES_DIR = DISTR_DIR / "gui" / "web" / "templates"
STATIC_DIR = DISTR_DIR / "gui" / "web" / "static"
DEFAULT_BASELINE_PATH = REPO_ROOT / ".decisions" / "anti_bloat_ratchet.json"

_EXCLUDED_DIR_PARTS = {"__pycache__", ".git", "node_modules", "vendor", ".pytest_cache"}
_ENTRYPOINT_BASENAMES = {"__init__.py", "__main__.py", "main.py", "app.py", "wsgi.py", "asgi.py", "conftest.py"}
_ROUTE_RE = re.compile(r"@\w+\.(get|post|put|patch|delete|websocket)\(\s*[\"']([^\"']+)[\"']")
_HTML_TEMPLATE_REF_RE = re.compile(r"[\"']([a-zA-Z0-9_./-]+\.html)[\"']")
_JS_REF_RE = re.compile(r"([a-zA-Z0-9_./-]+\.js)")


def _iter_files(root: Path, suffix: str) -> list[Path]:
    if not root.exists():
        return []
    out: list[Path] = []
    for path in root.rglob(f"*{suffix}"):
        if any(part in _EXCLUDED_DIR_PARTS for part in path.parts):
            continue
        if path.is_file():
            out.append(path)
    return sorted(out)


def _module_name(path: Path) -> str:
    rel = path.relative_to(REPO_ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _resolve_relative_import(current_mod: str, is_pkg: bool, level: int, module: str | None) -> str:
    parts = current_mod.split(".") if current_mod else []
    if not is_pkg and parts:
        parts = parts[:-1]
    if level > 1:
        parts = parts[: max(0, len(parts) - (level - 1))]
    if module:
        parts.extend(module.split("."))
    return ".".join(p for p in parts if p)


def _extract_imports(path: Path, current_mod: str) -> set[str]:
    try:
        source = path.read_text(encoding="utf-8", errors="replace")
        tree = ast.parse(source, filename=str(path))
    except SyntaxError:
        return set()
    is_pkg = path.name == "__init__.py"
    refs: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                refs.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                base = _resolve_relative_import(current_mod, is_pkg, node.level, node.module)
            else:
                base = node.module or ""
            if base:
                refs.add(base)
                for alias in node.names:
                    if alias.name != "*":
                        refs.add(f"{base}.{alias.name}")
    return refs


def _audit_python_reachability() -> dict[str, Any]:
    distr_py = _iter_files(DISTR_DIR, ".py")
    scripts_py = _iter_files(REPO_ROOT / "scripts", ".py")
    tests_py = _iter_files(REPO_ROOT / "tests", ".py")

    mod_to_path: dict[str, Path] = {}
    for p in distr_py:
        mod_to_path[_module_name(p)] = p

    prod_refs: set[str] = set()
    prod_text_blobs: list[str] = []
    for p in distr_py + scripts_py:
        mod = _module_name(p)
        prod_refs.update(_extract_imports(p, mod))
        try:
            prod_text_blobs.append(p.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            pass
    prod_corpus = "\n".join(prod_text_blobs)

    test_refs: set[str] = set()
    for p in tests_py:
        test_refs.update(_extract_imports(p, _module_name(p)))

    def _is_referenced(mod: str, filename: str, refs: set[str], corpus: str | None = None) -> bool:
        if mod in refs:
            return True
        prefix = mod + "."
        if any(r.startswith(prefix) for r in refs):
            return True
        if corpus is not None and (mod in corpus or f'"{filename}"' in corpus or f"'{filename}'" in corpus):
            return True
        return False

    zero_importers: list[dict[str, Any]] = []
    test_only: list[dict[str, Any]] = []
    dynamic_tool_plugins: list[dict[str, Any]] = []

    for mod, path in sorted(mod_to_path.items()):
        if path.name in _ENTRYPOINT_BASENAMES:
            continue
        if _is_referenced(mod, path.name, prod_refs, prod_corpus):
            continue
        rel_str = str(path.relative_to(REPO_ROOT)).replace("\\", "/")
        loc = sum(1 for _ in path.open("rb"))
        entry = {"path": rel_str, "module": mod, "loc": loc}
        if rel_str.startswith("distr/core/agent/tools/"):
            dynamic_tool_plugins.append(entry)
        elif _is_referenced(mod, path.name, test_refs):
            test_only.append(entry)
        else:
            zero_importers.append(entry)

    zero_importers.sort(key=lambda item: item["loc"], reverse=True)
    test_only.sort(key=lambda item: item["loc"], reverse=True)
    dynamic_tool_plugins.sort(key=lambda item: item["loc"], reverse=True)
    return {
        "total_python_files": len(distr_py),
        "zero_importers_count": len(zero_importers),
        "zero_importers_loc": sum(item["loc"] for item in zero_importers),
        "test_only_count": len(test_only),
        "test_only_loc": sum(item["loc"] for item in test_only),
        "dynamic_tool_plugins_count": len(dynamic_tool_plugins),
        "dynamic_tool_plugins_loc": sum(item["loc"] for item in dynamic_tool_plugins),
        "top_zero_importers": zero_importers[:25],
        "top_test_only": test_only[:25],
    }


def _audit_templates_and_static_js() -> dict[str, Any]:
    templates = _iter_files(TEMPLATES_DIR, ".html")
    static_js = _iter_files(STATIC_DIR, ".js")

    py_files = _iter_files(DISTR_DIR, ".py")
    html_texts: dict[Path, str] = {
        p: p.read_text(encoding="utf-8", errors="replace") for p in templates
    }
    js_texts: dict[Path, str] = {
        p: p.read_text(encoding="utf-8", errors="replace") for p in static_js
    }
    py_corpus = "\n".join(p.read_text(encoding="utf-8", errors="replace") for p in py_files)
    html_corpus = "\n".join(html_texts.values())

    referenced_templates: set[str] = set(_HTML_TEMPLATE_REF_RE.findall(py_corpus))
    referenced_templates.update(_HTML_TEMPLATE_REF_RE.findall(html_corpus))

    orphan_templates: list[dict[str, Any]] = []
    for tpl in templates:
        rel = str(tpl.relative_to(TEMPLATES_DIR)).replace("\\", "/")
        if rel in referenced_templates or tpl.name in referenced_templates:
            continue
        if rel in py_corpus or rel in html_corpus:
            continue
        loc = sum(1 for _ in tpl.open("rb"))
        orphan_templates.append({"path": str(tpl.relative_to(REPO_ROOT)), "loc": loc})

    all_js_corpus = "\n".join(js_texts.values())
    combined_non_self = py_corpus + "\n" + html_corpus
    orphan_js: list[dict[str, Any]] = []
    for js_file in static_js:
        rel_static = str(js_file.relative_to(STATIC_DIR)).replace("\\", "/")
        basename = js_file.name
        if rel_static in combined_non_self or basename in combined_non_self:
            continue
        # Check if imported by any OTHER js file
        other_js_has_ref = any(
            (rel_static in txt or basename in txt)
            for other_path, txt in js_texts.items()
            if other_path != js_file
        )
        if other_js_has_ref:
            continue
        loc = sum(1 for _ in js_file.open("rb"))
        orphan_js.append({"path": str(js_file.relative_to(REPO_ROOT)), "loc": loc})

    orphan_templates.sort(key=lambda i: i["loc"], reverse=True)
    orphan_js.sort(key=lambda i: i["loc"], reverse=True)
    return {
        "total_templates": len(templates),
        "orphan_templates_count": len(orphan_templates),
        "orphan_templates_loc": sum(i["loc"] for i in orphan_templates),
        "top_orphan_templates": orphan_templates[:20],
        "total_static_js": len(static_js),
        "orphan_static_js_count": len(orphan_js),
        "orphan_static_js_loc": sum(i["loc"] for i in orphan_js),
        "top_orphan_static_js": orphan_js[:20],
    }


def _audit_god_files() -> dict[str, Any]:
    files = _iter_files(DISTR_DIR, ".py") + _iter_files(DISTR_DIR, ".js")
    sized: list[dict[str, Any]] = []
    for p in files:
        loc = sum(1 for _ in p.open("rb"))
        if loc > 800:
            sized.append({"path": str(p.relative_to(REPO_ROOT)), "loc": loc})
    sized.sort(key=lambda i: i["loc"], reverse=True)
    over_1500 = [i for i in sized if i["loc"] > 1500]
    return {
        "files_over_800_loc": len(sized),
        "files_over_1500_loc": len(over_1500),
        "max_file_loc": sized[0]["loc"] if sized else 0,
        "top_god_files": sized[:15],
    }


def _audit_fallow_dupes() -> dict[str, Any]:
    fallow_bin = shutil.which("fallow")
    if not fallow_bin:
        return {"available": False}
    proc = subprocess.run(
        [fallow_bin, "dupes", "--root", str(STATIC_DIR), "--format", "json", "--quiet"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if proc.returncode not in (0, 1) or not proc.stdout.strip():
        return {"available": True, "error": proc.stderr.strip()[:300]}
    try:
        data = json.loads(proc.stdout)
        stats = data.get("stats") if isinstance(data, dict) else {}
        return {
            "available": True,
            "clone_groups": int((stats or {}).get("clone_groups") or len(data.get("clone_groups") or [])),
            "duplicated_lines": int((stats or {}).get("duplicated_lines") or 0),
            "duplication_percentage": float((stats or {}).get("duplication_percentage") or 0.0),
        }
    except ValueError:
        return {"available": True, "error": "invalid_json"}


def run_audit(coverage_json: Path | None = None) -> dict[str, Any]:
    py = _audit_python_reachability()
    web = _audit_templates_and_static_js()
    god = _audit_god_files()
    fallow_dupes = _audit_fallow_dupes()

    heatmap_summary: dict[str, Any] = {"loaded": False}
    if coverage_json and coverage_json.exists():
        try:
            cov_data = json.loads(coverage_json.read_text(encoding="utf-8"))
            hits = cov_data.get("hits") if isinstance(cov_data, dict) else {}
            if isinstance(hits, dict):
                tier1 = [i for i in py["top_zero_importers"] if int(hits.get(i["path"], 0)) == 0]
                heatmap_summary = {
                    "loaded": True,
                    "files_tracked": len(hits),
                    "tier1_zero_hit_candidates": len(tier1),
                }
        except ValueError:
            heatmap_summary = {"loaded": False, "error": "invalid_json"}

    metrics = {
        "python_zero_importers": py["zero_importers_count"],
        "python_test_only_orphans": py["test_only_count"],
        "orphan_templates": web["orphan_templates_count"],
        "orphan_static_js": web["orphan_static_js_count"],
        "god_files_over_800_loc": god["files_over_800_loc"],
        "god_files_over_1500_loc": god["files_over_1500_loc"],
        "max_file_loc": god["max_file_loc"],
        "fallow_js_duplicated_lines": int(fallow_dupes.get("duplicated_lines") or 0),
    }
    return {
        "metrics": metrics,
        "python": py,
        "web": web,
        "god_files": god,
        "fallow_static_js_dupes": fallow_dupes,
        "runtime_heatmap": heatmap_summary,
    }


def check_ratchet(metrics: dict[str, int], baseline_path: Path) -> dict[str, Any]:
    if not baseline_path.exists():
        return {"ok": False, "error": f"Baseline not found: {baseline_path}", "regressions": []}
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    ceilings = baseline.get("ceilings") if isinstance(baseline, dict) else {}
    regressions: list[dict[str, Any]] = []
    improvements: list[dict[str, Any]] = []
    for key, current in metrics.items():
        if key not in ceilings:
            continue
        limit = int(ceilings[key])
        if current > limit:
            regressions.append({"metric": key, "current": current, "ceiling": limit, "delta": current - limit})
        elif current < limit:
            improvements.append({"metric": key, "current": current, "ceiling": limit, "delta": current - limit})
    return {"ok": not regressions, "regressions": regressions, "improvements": improvements}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="DecisionsAI cross-language reachability & anti-bloat ratchet.")
    parser.add_argument("--json", action="store_true", help="Print JSON output on stdout.")
    parser.add_argument("--write-baseline", action="store_true", help="Write current metrics as ratchet baseline.")
    parser.add_argument("--ratchet-check", action="store_true", help="Fail (exit 1) if any metric exceeds baseline.")
    parser.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE_PATH, help="Path to ratchet baseline JSON.")
    parser.add_argument("--coverage-json", type=Path, default=None, help="Optional Stage 2 runtime heatmap JSON.")
    args = parser.parse_args(argv)

    report = run_audit(coverage_json=args.coverage_json)
    if args.write_baseline:
        args.baseline.parent.mkdir(parents=True, exist_ok=True)
        payload = {"schema_version": 1, "ceilings": report["metrics"]}
        args.baseline.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        report["baseline_written"] = str(args.baseline)

    exit_code = 0
    if args.ratchet_check:
        ratchet = check_ratchet(report["metrics"], args.baseline)
        report["ratchet"] = ratchet
        if not ratchet["ok"]:
            exit_code = 1

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        m = report["metrics"]
        print("DecisionsAI Stage 1 Cross-Language Bloat & Reachability Audit")
        print(f"  Python zero-importer modules: {m['python_zero_importers']} ({report['python']['zero_importers_loc']} LOC)")
        print(f"  Python test-only modules:     {m['python_test_only_orphans']} ({report['python']['test_only_loc']} LOC)")
        print(f"  Orphan Jinja templates:       {m['orphan_templates']} ({report['web']['orphan_templates_loc']} LOC)")
        print(f"  Orphan static JS files:       {m['orphan_static_js']} ({report['web']['orphan_static_js_loc']} LOC)")
        print(f"  God files (>1500 LOC):        {m['god_files_over_1500_loc']} (max={m['max_file_loc']} LOC)")
        if args.ratchet_check:
            print(f"  Ratchet check: {'PASS' if exit_code == 0 else 'FAIL'}")
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
