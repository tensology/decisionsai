#!/usr/bin/env python3
"""Expose pytest JUnit failures in GitHub annotations and the step summary.

H10 hardening (gstack flaky-run/quarantine pattern):
- Never treats a missing, empty, or 0-testcase JUnit report as green (fails closed).
- Supports explicit failure classification tags (regression, pre_existing, flaky, stale_test)
  with a recorded reason per test.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import xml.etree.ElementTree as ET
from pathlib import Path

VALID_CLASSIFICATIONS = frozenset({"regression", "pre_existing", "flaky", "stale_test"})


def _escape_command(value: str) -> str:
    return str(value).replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def _failure_path(classname: str) -> str:
    clean = re.sub(r"\[[^]]*]", "", classname or "")
    return clean.replace(".", "/") + ".py" if clean else ".github"


def _load_classifications(path: Path | None) -> dict[str, dict[str, str]]:
    if path is None or not path.exists():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return {}
    out: dict[str, dict[str, str]] = {}
    for test_name, entry in raw.items():
        if isinstance(entry, dict):
            kind = str(entry.get("kind") or "regression").strip().lower()
            if kind not in VALID_CLASSIFICATIONS:
                kind = "regression"
            reason = str(entry.get("reason") or "").strip()
            out[str(test_name)] = {"kind": kind, "reason": reason}
    return out


def summarize(
    path: Path,
    *,
    classifications: dict[str, dict[str, str]] | None = None,
) -> tuple[list[str], str, int]:
    """Return (annotations, markdown_summary, total_testcases).

    Raises ValueError when the JUnit report is missing, empty, or has zero testcases.
    """
    if not path.exists() or path.stat().st_size == 0:
        raise ValueError(f"JUnit XML report is missing or empty: {path}")
    root = ET.parse(path).getroot()
    cases = list(root.iter("testcase"))
    if not cases:
        raise ValueError(f"JUnit XML report contains zero testcases: {path}")

    cls_map = classifications or {}
    annotations: list[str] = []
    sections: list[str] = ["## Pytest default-suite failures", ""]
    for case in cases:
        failures = list(case.findall("failure")) + list(case.findall("error"))
        for failure in failures:
            name = f"{case.get('classname', '')}::{case.get('name', '')}".strip(":")
            detail = (failure.text or failure.get("message") or "pytest failure").strip()
            concise = detail[-4000:]
            meta = cls_map.get(name) or {"kind": "regression", "reason": ""}
            tag = meta["kind"]
            reason = meta["reason"]
            header = f"### `{name}` [{tag}]" + (f" - {reason}" if reason else "")
            annotations.append(
                f"::error file={_failure_path(case.get('classname', ''))},title="
                f"{_escape_command(f'[{tag}] {name}')}::{_escape_command(concise)}"
            )
            sections.extend([header, "", "```text", concise, "```", ""])
    if not annotations:
        sections.extend([f"All {len(cases)} testcase(s) passed; no failures present in the JUnit file.", ""])
    return annotations, "\n".join(sections), len(cases)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("junit", type=Path)
    parser.add_argument("--github-annotations", action="store_true")
    parser.add_argument("--classifications", type=Path, default=None)
    args = parser.parse_args()
    try:
        annotations, markdown, _ = summarize(
            args.junit,
            classifications=_load_classifications(args.classifications),
        )
    except (ValueError, ET.ParseError) as exc:
        print(f"ERROR: {exc}")
        return 2
    if args.github_annotations:
        for annotation in annotations:
            print(annotation)
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary_path:
            with Path(summary_path).open("a", encoding="utf-8") as handle:
                handle.write(markdown + "\n")
    else:
        print(markdown)
    return 0 if annotations else 1


if __name__ == "__main__":
    raise SystemExit(main())
