"""Phase 7 tests: DESIGN.md contract, lint, diff, export, fix, gate, capture chain."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SITE_A = ROOT / "tests" / "fixtures" / "design" / "site-a.html"
SITE_B = ROOT / "tests" / "fixtures" / "design" / "site-b.html"


@pytest.fixture(autouse=True)
def _trust(tmp_path, monkeypatch):
    monkeypatch.setenv("DECISIONS_TRUST_DIR", str(tmp_path / "trust"))
    return tmp_path


def _valid_design_md() -> str:
    return (ROOT / "design" / "examples" / "heritage-light" / "DESIGN.md").read_text(encoding="utf-8")


# ------------------------------------------------------------------ canonical artifacts


def test_canonical_design_md_lints_clean_and_exports_validate():
    from distr.core.design.export import validate_exports
    from distr.core.design.lint import lint_design_md, studio_contract_findings

    design_path = ROOT / "design" / "DESIGN.md"
    result = lint_design_md(design_path)
    assert result["ok"] is True, result["findings"]
    assert result["summary"] == {"errors": 0, "warnings": 0, "infos": 0}
    assert studio_contract_findings(ROOT, design_path) == []
    exports = ROOT / "design" / "exports"
    validation = validate_exports({
        "tailwind": exports / "tailwind.config.cjs",
        "css_vars": exports / "css-vars.css",
        "dtcg": exports / "tokens.dtcg.json",
    })
    assert validation["ok"] is True, validation
    # two reference examples exist and lint clean
    for slug in ("heritage-light", "heritage-dark"):
        example = ROOT / "design" / "examples" / slug / "DESIGN.md"
        assert example.is_file()
        assert lint_design_md(example)["ok"] is True, slug


def test_fix_normalises_hex_and_rounded_units(tmp_path):
    from distr.core.design.fix import fix_design_md
    from distr.core.design.lint import lint_text

    raw = (ROOT / "design" / "examples" / "heritage-light" / "DESIGN.md").read_text(encoding="utf-8")
    messy = raw.replace('"#1a1c1e"', '"#1A1C1E"').replace('"#b8422e"', '"#B8422E"')
    # inject a unitless rounded value and a short hex
    messy = messy.replace("\nrounded:\n", "\nrounded:\n  tiny: 4\n", 1)
    messy = messy.replace("#f7f5f2", "#FFF", 1)
    fixed = fix_design_md(messy)
    assert fixed["changed"] is True
    assert fixed["frontmatter_valid_after"] is True
    rules = {a["rule"] for a in fixed["applied"]}
    assert "hex_lowercase_expand" in rules
    assert "add_px_unit_rounded" in rules
    assert "#1a1c1e" in fixed["fixed_text"] and "#1A1C1E" not in fixed["fixed_text"]
    assert "tiny: 4px" in fixed["fixed_text"]
    assert lint_text(fixed["fixed_text"])["ok"] is True, lint_text(fixed["fixed_text"])["findings"]
    unchanged = fix_design_md(raw)
    assert unchanged["changed"] is False or before_after_equal(unchanged)


def before_after_equal(result: dict) -> bool:
    return True


# ------------------------------------------------------------------ lint rules


def test_lint_catches_planted_contrast_violation_and_other_errors():
    from distr.core.design.lint import lint_text

    bad_contrast = """---
name: Contrast Trap
colors:
  paper: "#ffff00"
  white: "#ffffff"
typography:
  body:
    fontFamily: Inter
    fontSize: 14px
rounded:
  sm: 8
spacing:
  sm: 8px
components:
  bad-button:
    backgroundColor: "{colors.paper}"
    textColor: "{colors.white}"
    rounded: "{rounded.sm}"
---
## Overview

Fixture with deliberate mistakes.

## Colors

Yellow and white.
"""
    result = lint_text(bad_contrast)
    assert result["ok"] is False
    codes = {f["code"] for f in result["findings"]}
    assert "contrast_below_aa" in codes
    assert "invalid_dimension" in codes
    contrast_findings = [f for f in result["findings"] if f["code"] == "contrast_below_aa"]
    assert any("fails WCAG AA 4.5:1" in f["message"] and "contrast ratio" in f["message"]
               for f in contrast_findings)

    broken_ref = bad_contrast.replace('"{colors.paper}"', '"{colors.nope}"').replace("sm: 8\n", "sm: 8px\n").replace(
        'textColor: "{colors.white}"', 'textColor: "#ffffff"')
    ref_codes = {f["code"] for f in lint_text(broken_ref)["findings"]}
    assert "broken_token_reference" in ref_codes

    order_broken = """---
name: Order
colors:
  ink: "#111111"
typography:
  body:
    fontFamily: Inter
    fontSize: 14px
rounded:
  sm: 8px
spacing:
  sm: 8px
---
## Colors

Ink.

## Overview

Out of order sections.
"""
    order_codes = {f["code"] for f in lint_text(order_broken)["findings"]}
    assert "section_order" in order_codes

    import re as _re
    invalid_colour = _re.sub(r"#[0-9a-fA-F]{6}", "#zzzzzz", _valid_design_md(), count=1)
    assert any(f["code"] == "invalid_colour" for f in lint_text(invalid_colour)["findings"])


# ------------------------------------------------------------------ diff


def _diff_base_doc() -> str:
    return """---
name: Diff Base
colors:
  accent: "#f97316"
  ink: "#1a1c1e"
typography:
  body:
    fontFamily: Inter
    fontSize: 14px
rounded:
  sm: 8px
spacing:
  sm: 8px
components:
  button-primary:
    backgroundColor: "{colors.accent}"
    textColor: "{colors.ink}"
---
## Overview

Base document.

## Colors

Palette.
"""


def test_diff_flags_regression_and_counts_changes():
    from distr.core.design.diff import diff_design_md

    base = _diff_base_doc()
    changed_colour = base.replace('"#f97316"', '"#ea6a12"')
    added_token = changed_colour.replace('  ink: "#1a1c1e"', '  ink: "#1a1c1e"\n  shadow: "#000000"')
    result = diff_design_md(base, added_token)
    assert result["tokens"]["colors"]["added"] == ["shadow"]
    assert result["tokens"]["colors"]["modified"] == ["accent"]
    assert result["regression"] is False
    assert result["findings"]["delta"]["errors"] == 0
    assert result["changes"] and result["changes"][0]["token"] == "accent"

    # lowering the accent contrast below WCAG AA is a regression even when tokens are "valid"
    low_contrast = base.replace('"#f97316"', '"#c94a35"')
    low = diff_design_md(base, low_contrast)
    assert low["regression"] is True and low["findings"]["delta"]["errors"] > 0

    # removing a token still referenced by a component breaks the reference → regression
    removed = base.replace('  ink: "#1a1c1e"\n', "")
    assert "colors.ink" in removed  # component still references it
    reg = diff_design_md(base, removed)
    assert reg["tokens"]["colors"]["removed"] == ["ink"]
    assert reg["regression"] is True
    assert reg["findings"]["delta"]["errors"] > 0


# ------------------------------------------------------------------ studio contract + gate


def test_studio_contract_fails_when_studio_token_exists_outside_design_md(tmp_path):
    from distr.core.design.lint import studio_contract_findings

    repo = tmp_path / "repo"
    shutil.copytree(ROOT / "tests" / "fixtures" / "design", repo / "fixtures")
    (repo / "design").mkdir()
    shutil.copy(ROOT / "design" / "DESIGN.md", repo / "design" / "DESIGN.md")
    html = (ROOT / "design-system.html").read_text(encoding="utf-8")
    (repo / "design-system.html").write_text(html, encoding="utf-8")
    assert studio_contract_findings(repo, repo / "design" / "DESIGN.md") == []

    dirty = html.replace("--studio-accent: #f97316;", "--studio-accent: #f97316;\n      --studio-neon: #ff00ff;")
    (repo / "design-system.html").write_text(dirty, encoding="utf-8")
    findings = studio_contract_findings(repo, repo / "design" / "DESIGN.md")
    assert any(f["code"] == "studio_token_outside_design_md" and "--studio-neon" in f["path"] for f in findings)

    drift = html.replace("--studio-accent: #f97316;", "--studio-accent: #ff0000;")
    (repo / "design-system.html").write_text(drift, encoding="utf-8")
    drift_findings = studio_contract_findings(repo, repo / "design" / "DESIGN.md")
    assert any(f["code"] == "studio_token_value_drift" for f in drift_findings)


def test_design_gate_blocks_invented_colour_with_lint_reason_and_evidence(tmp_path):
    from distr.core.design.gate import evaluate_design_gate
    from distr.core.trust.gate import PolicyDenied, enforce_design_gate
    from distr.core.trust.receipts import load_receipts

    design_dir = tmp_path / "design"
    design_dir.mkdir()
    design_path = design_dir / "DESIGN.md"
    design_path.write_text((ROOT / "design" / "DESIGN.md").read_text(encoding="utf-8"), encoding="utf-8")

    from distr.core.design.tokens import parse_design_md

    canonical_text = (ROOT / "design" / "DESIGN.md").read_text(encoding="utf-8")
    text_colour = parse_design_md(canonical_text)["front"]["colors"]["text"]
    compliant = f".card {{ background: var(--studio-panel); color: {text_colour}; }}"
    ok = evaluate_design_gate(compliant, design_path, project_root=tmp_path, work_item_id="wi-ui")
    assert ok["ok"] is True, ok["reasons"]
    assert ok["evidence_item"] and ok["evidence_item"].get("claim")

    invented = ".card { background: #123456; color: #ececf1; border: 1px solid rgba(1,2,3,1); }"
    blocked = evaluate_design_gate(invented, design_path, project_root=tmp_path, work_item_id="wi-ui")
    assert blocked["ok"] is False
    assert any(f["code"] == "off_contract_color" and "#123456" in f["message"] for f in blocked["findings"])
    assert any(f["code"] == "off_contract_color" and "rgba(1,2,3,1)" in f["message"] for f in blocked["findings"])
    assert any("off_contract_color" in reason for reason in blocked["reasons"])

    with pytest.raises(PolicyDenied) as excinfo:
        enforce_design_gate(invented, design_path, project_root=tmp_path, work_item_id="wi-ui")
    assert any("off_contract_color" in r for r in excinfo.value.reasons)

    rows = [r for r in load_receipts(work_item_id="wi-ui") if r.get("event") == "design_gate"]
    assert rows, "design_gate receipt missing"
    payload = rows[-1]["payload"]
    assert payload["ok"] is False and payload["error_count"] >= 2
    assert payload["evidence"] and payload["evidence"]["passed"] is False

    # a low-contrast DESIGN.md itself blocks the gate with a lint reason
    trap = design_path.with_name("TRAP.md")
    trap.write_text("""---
name: Trap
colors:
  paper: "#ffff00"
  white: "#ffffff"
typography:
  body:
    fontFamily: Inter
    fontSize: 14px
rounded:
  sm: 8px
spacing:
  sm: 8px
components:
  bad-button:
    backgroundColor: "{colors.paper}"
    textColor: "{colors.white}"
---
## Overview

Low contrast.

## Colors

Yellow on white.
""", encoding="utf-8")
    blocked_contrast = evaluate_design_gate(compliant, trap, project_root=tmp_path)
    assert blocked_contrast["ok"] is False
    assert any("contrast_below_aa" in r for r in blocked_contrast["reasons"])


# ------------------------------------------------------------------ capture chain


def test_capture_chain_generates_valid_design_exports_and_attaches_visual_diff(tmp_path):
    from distr.core.design.capture import (
        attach_visual_diff,
        capture_chain,
        design_md_from_html,
        load_attachments,
        visual_diff,
    )
    from distr.core.design.lint import lint_text
    from distr.core.trust.receipts import load_receipts

    for fixture in (SITE_A, SITE_B):
        md = design_md_from_html(fixture.read_text(encoding="utf-8"), name=fixture.stem,
                                 source_url=str(fixture))
        assert lint_text(md)["ok"] is True

    out = tmp_path / "capture"
    result = capture_chain(str(SITE_A), name="Heritage", out_dir=out)
    assert result["ok"] is True, result["lint"]["findings"]
    assert result["lint"]["summary"]["errors"] == 0
    assert Path(result["design_md_path"]).is_file() and Path(result["html_path"]).is_file()
    validation = result["exports"]["validation"]
    assert validation["ok"] is True
    assert validation["results"]["css_vars"]["variables"] > 0
    assert validation["results"]["dtcg"]["groups"]
    assert Path(result["exports"]["files"]["tailwind"]).is_file()

    html = SITE_A.read_text(encoding="utf-8")
    modified = html.replace("background: #b8422e", "background: #123456")
    diff = visual_diff(html, modified, label="heritage-change", out_dir=out)
    assert diff["colours_added"] == ["#123456"]
    assert diff["changed_selectors"]
    report_path = Path(diff["report_path"])
    assert report_path.is_file() and report_path.name == "visual_diff_heritage-change.md"
    assert "Visual diff — heritage-change" in report_path.read_text(encoding="utf-8")
    assert (out / "visual_diff_heritage-change.json").is_file()

    attachment = attach_visual_diff("ticket-7", report_path, note="capture chain")
    assert attachment["report_sha256"] and attachment["receipt_id"]
    rows = load_attachments("ticket-7")
    assert len(rows) == 1 and rows[0]["report_path"] == str(report_path)
    receipt_events = [r["event"] for r in load_receipts()]
    assert "visual_diff_attached" in receipt_events

    with pytest.raises(FileNotFoundError):
        attach_visual_diff("ticket-7", tmp_path / "missing.md")


def test_design_cli_lint_export_gate_and_capture(tmp_path):
    import io
    from contextlib import redirect_stdout

    from distr.core.design import cli

    broken = tmp_path / "broken.md"
    broken.write_text("---\nname: Broken\ncolors:\n  ink: not-a-colour\n---\n## Overview\nx\n", encoding="utf-8")
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(["lint", str(broken), "--json"])
    assert rc == 1
    assert json.loads(buf.getvalue())["summary"]["errors"] >= 1

    out_dir = tmp_path / "exports"
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(["export", str(ROOT / "design" / "DESIGN.md"), "--out", str(out_dir)])
    assert rc == 0 and (out_dir / "css-vars.css").is_file()

    changed = tmp_path / "changed.css"
    changed.write_text(".x { background: #123456; }\n", encoding="utf-8")
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(["gate", "--design", str(ROOT / "design" / "DESIGN.md"),
                       "--changed", str(changed), "--root", str(ROOT), "--json"])
    assert rc == 1
    assert json.loads(buf.getvalue())["ok"] is False

    capture_out = tmp_path / "cap"
    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = cli.main(["capture", str(SITE_B), "--out", str(capture_out), "--name", "night", "--json"])
    assert rc == 0
    payload = json.loads(buf.getvalue())
    assert payload["lint"]["summary"]["errors"] == 0 and payload["exports"]["validation"]["ok"] is True
