#!/usr/bin/env python3
"""Static i18n key extractor and coverage inventory for DecisionsAI.

Scans Jinja templates, frontend JS files, and Python/PyQt files for:
- data-i18n / data-i18n-title / data-i18n-aria-label / data-i18n-placeholder
- Jinja {{ t('key', ...) }} and {{ tp('key', ...) }}
- JS DecisionsI18n.t('key', ...) and DecisionsI18n.tp('key', ...)
- Python translate('key', ...), translate_plural('key', ...), qt_t('key', ...)

Usage:
    python scripts/i18n_extract.py [--json]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Dict, List, Set

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from distr.core.i18n import CATALOG, DEFAULT_LANGUAGE  # noqa: E402

HTML_ATTR_RE = re.compile(r'data-i18n(?:-(?:title|aria-label|placeholder))?=["\']([a-zA-Z0-9_.-]+)["\']')
JINJA_CALL_RE = re.compile(r'\btp?\(\s*["\']([a-zA-Z0-9_.-]+)["\']')
JS_CALL_RE = re.compile(r'DecisionsI18n\.tp?\(\s*["\']([a-zA-Z0-9_.-]+)["\']')
PY_CALL_RE = re.compile(r'\b(?:translate|translate_plural|qt_t|qt_tp)\(\s*["\']([a-zA-Z0-9_.-]+)["\']')


def scan_keys() -> Dict[str, object]:
    used: Dict[str, List[str]] = {}

    def record(key: str, rel: str, line_no: int) -> None:
        used.setdefault(key, []).append(f"{rel}:{line_no}")

    templates_dir = ROOT / "distr" / "gui" / "web" / "templates"
    for path in sorted(templates_dir.rglob("*.html")):
        rel = str(path.relative_to(ROOT))
        for idx, line in enumerate(path.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            for rx in (HTML_ATTR_RE, JINJA_CALL_RE):
                for m in rx.finditer(line):
                    record(m.group(1), rel, idx)

    static_dir = ROOT / "distr" / "gui" / "web" / "static"
    for path in sorted(static_dir.rglob("*.js")):
        if ".min." in path.name or "vendor" in path.parts:
            continue
        rel = str(path.relative_to(ROOT))
        for idx, line in enumerate(path.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            for m in JS_CALL_RE.finditer(line):
                record(m.group(1), rel, idx)

    distr_dir = ROOT / "distr"
    for path in sorted(distr_dir.rglob("*.py")):
        if "seed-corpus-pack" in path.parts:
            continue
        rel = str(path.relative_to(ROOT))
        for idx, line in enumerate(path.read_text(encoding="utf-8", errors="ignore").splitlines(), 1):
            for m in PY_CALL_RE.finditer(line):
                record(m.group(1), rel, idx)

    defined: Set[str] = set(CATALOG[DEFAULT_LANGUAGE].keys())
    referenced: Set[str] = set(used.keys())
    missing_from_catalog = sorted(referenced - defined)
    unused_in_code = sorted(defined - referenced)

    return {
        "defined_count": len(defined),
        "referenced_count": len(referenced),
        "missing_from_catalog": missing_from_catalog,
        "unused_in_code_count": len(unused_in_code),
        "references": {k: sorted(set(v)) for k, v in sorted(used.items())},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Extract and audit DecisionsAI i18n keys.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")
    args = parser.parse_args()

    report = scan_keys()
    if args.as_json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(f"Defined catalog keys:    {report['defined_count']}")
        print(f"Referenced code keys:    {report['referenced_count']}")
        print(f"Missing from catalog:    {len(report['missing_from_catalog'])}")
        for k in report["missing_from_catalog"]:
            print(f"  - MISSING: {k}")
    return 1 if report["missing_from_catalog"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
