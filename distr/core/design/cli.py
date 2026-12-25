#!/usr/bin/env python3
"""CLI for the DESIGN.md contract.

Usage:
  python -m distr.core.design.cli lint PATH [--json]
  python -m distr.core.design.cli diff BEFORE AFTER [--json]
  python -m distr.core.design.cli export DESIGN_MD --out DIR
  python -m distr.core.design.cli check-studio [--root DIR] [--design PATH]
  python -m distr.core.design.cli gate --design PATH --changed FILE
  python -m distr.core.design.cli fix PATH [--write]
  python -m distr.core.design.cli capture TARGET --out DIR [--name NAME]
  python -m distr.core.design.cli visual-diff BEFORE AFTER --label NAME --out DIR
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from distr.core.design.capture import capture_chain, visual_diff  # noqa: E402
from distr.core.design.diff import diff_design_md  # noqa: E402
from distr.core.design.export import export_all  # noqa: E402
from distr.core.design.fix import fix_design_md  # noqa: E402
from distr.core.design.gate import evaluate_design_gate  # noqa: E402
from distr.core.design.lint import lint_design_md, studio_contract_findings  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="decisions design", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p_lint = sub.add_parser("lint")
    p_lint.add_argument("path")
    p_lint.add_argument("--json", dest="as_json", action="store_true")

    p_diff = sub.add_parser("diff")
    p_diff.add_argument("before")
    p_diff.add_argument("after")
    p_diff.add_argument("--json", dest="as_json", action="store_true")

    p_export = sub.add_parser("export")
    p_export.add_argument("design_md")
    p_export.add_argument("--out", required=True)

    p_studio = sub.add_parser("check-studio")
    p_studio.add_argument("--root", default=".")
    p_studio.add_argument("--design", default="")
    p_studio.add_argument("--json", dest="as_json", action="store_true")

    p_gate = sub.add_parser("gate")
    p_gate.add_argument("--design", default="design/DESIGN.md")
    p_gate.add_argument("--changed", required=True, help="File with changed UI code/text")
    p_gate.add_argument("--root", default=".")
    p_gate.add_argument("--json", dest="as_json", action="store_true")

    p_fix = sub.add_parser("fix")
    p_fix.add_argument("path")
    p_fix.add_argument("--write", action="store_true")

    p_cap = sub.add_parser("capture")
    p_cap.add_argument("target")
    p_cap.add_argument("--out", required=True)
    p_cap.add_argument("--name", default="")
    p_cap.add_argument("--json", dest="as_json", action="store_true")

    p_vd = sub.add_parser("visual-diff")
    p_vd.add_argument("before")
    p_vd.add_argument("after")
    p_vd.add_argument("--label", default="change")
    p_vd.add_argument("--out", default="")
    p_vd.add_argument("--json", dest="as_json", action="store_true")

    args = parser.parse_args(argv)

    if args.command == "lint":
        result = lint_design_md(args.path)
        if args.as_json:
            print(json.dumps(result, indent=2))
        else:
            print(f"{args.path}: {result['summary']['errors']} errors, {result['summary']['warnings']} warnings")
            for f in result["findings"]:
                print(f"  [{f['severity']}] {f['code']} {f['path']}: {f['message']}")
        return 0 if result["ok"] else 1
    if args.command == "diff":
        result = diff_design_md(Path(args.before).read_text(encoding="utf-8"),
                                Path(args.after).read_text(encoding="utf-8"))
        if args.as_json:
            print(json.dumps(result, indent=2))
        else:
            print(f"regression={result['regression']} delta={result['findings']['delta']}")
            for group, diff in result["tokens"].items():
                if any(diff.values()):
                    print(f"  {group}: +{diff['added']} -{diff['removed']} ~{diff['modified']}")
        return 1 if result["regression"] else 0
    if args.command == "export":
        result = export_all(Path(args.design_md).read_text(encoding="utf-8"), args.out)
        print(f"exported {', '.join(sorted(result['files']))} · validation ok={result['validation']['ok']}")
        return 0 if result["validation"]["ok"] else 1
    if args.command == "check-studio":
        findings = studio_contract_findings(args.root, args.design or None)
        if args.as_json:
            print(json.dumps(findings, indent=2))
        else:
            print(f"studio contract: {len(findings)} finding(s)")
            for f in findings:
                print(f"  [{f['severity']}] {f['code']} {f['path']}: {f['message']}")
        return 1 if any(f["severity"] == "error" for f in findings) else 0
    if args.command == "gate":
        changed = Path(args.changed).read_text(encoding="utf-8")
        result = evaluate_design_gate(changed, args.design, project_root=args.root)
        if args.as_json:
            print(json.dumps(result, indent=2, default=str))
        else:
            print(("PASS" if result["ok"] else "BLOCKED") + f" gate ({result['errors']} errors)")
            for reason in result["reasons"]:
                print(f"  - {reason}")
        return 0 if result["ok"] else 1
    if args.command == "fix":
        text = Path(args.path).read_text(encoding="utf-8")
        result = fix_design_md(text)
        if args.write and result["changed"]:
            Path(args.path).write_text(result["fixed_text"], encoding="utf-8")
        print(f"fix: {len(result['applied'])} change(s); written={bool(args.write and result['changed'])}")
        for item in result["applied"]:
            print(f"  {item['rule']}: {item['before']} → {item['after']}")
        return 0
    if args.command == "capture":
        result = capture_chain(args.target, name=args.name, out_dir=args.out)
        if args.as_json:
            print(json.dumps({k: v for k, v in result.items() if k != "design_text"}, indent=2, default=str))
        else:
            print(f"capture {result['source']} → {result['design_md_path']} "
                  f"(lint {'ok' if result['lint']['ok'] else 'fail'}, exports ok={result['exports']['validation']['ok']})")
        return 0 if result["ok"] else 1
    if args.command == "visual-diff":
        result = visual_diff(Path(args.before).read_text(encoding="utf-8"),
                             Path(args.after).read_text(encoding="utf-8"),
                             label=args.label, out_dir=args.out or None)
        if args.as_json:
            print(json.dumps(result, indent=2, default=str))
        else:
            print(f"visual diff {args.label}: similarity={result['similarity']} "
                  f"colours +{len(result['colours_added'])} -{len(result['colours_removed'])} "
                  f"selectors +{len(result['added_selectors'])} -{len(result['removed_selectors'])}")
            if result["report_path"]:
                print(f"  report: {result['report_path']}")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
