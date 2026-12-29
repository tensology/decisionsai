"""100x Real-Artifact Torture & Fuzz Suite for ALL Everyday Personal-Assistant Tools.

Hammers the ACTUAL production ``_run()`` methods of every everyday tool on real
generated files (PIL PNG/RGBA/JPEG/WebP/1x1/large/corrupt, real XLSX, CSV, JSON,
MD, VCF, ICS, 0-byte, Unicode, spaces, path traversal) to surface real crashes,
shadowed imports, unhandled exceptions, and broken edge cases.
"""
from __future__ import annotations

import json
from pathlib import Path
from queue import Queue

from hypothesis import given, settings as hyp_settings
from hypothesis import strategies as st
from PIL import Image
import pytest

from distr.core.agent.services.llm.image_utils import convert_image_to_base64
from distr.core.agent.tools.files.convert_document import ConvertDocumentTool
from distr.core.agent.tools.files.document_extractor import DocumentExtractorTool
from distr.core.agent.tools.files.file_operations import FileOperationsTool
from distr.core.agent.tools.files.pdf_page_extractor import PDFPageExtractorTool
from distr.core.agent.tools.files.spreadsheet_surgeon import SpreadsheetSurgeonTool
from distr.core.agent.tools.integrations.mobile_life_tool import MobileLifeTool
from distr.core.agent.tools.integrations.send_file_to_telegram import SendFileToTelegramTool
from distr.core.evals.real_pipeline_harness import make_real_routine_png


@pytest.mark.parametrize(
    ("mode", "size", "ext", "fmt"),
    [
        ("RGB", (640, 360), ".png", "PNG"),
        ("RGBA", (437, 739), ".png", "PNG"),
        ("L", (128, 128), ".jpg", "JPEG"),
        ("RGB", (1, 1), ".png", "PNG"),
        ("RGB", (2400, 1800), ".jpg", "JPEG"),
        ("RGBA", (300, 200), ".webp", "WEBP"),
    ],
)
def test_real_image_conversion_across_formats_and_modes(tmp_path, mode, size, ext, fmt):
    """Real PIL images of every common mode/size/format must convert cleanly to base64."""
    img_path = tmp_path / f"sample_{mode}_{size[0]}x{size[1]}{ext}"
    Image.new(mode, size, color=128 if mode == "L" else (40, 120, 200)).save(img_path, format=fmt)

    b64, mime = convert_image_to_base64(str(img_path), convert_to_webp=True)
    assert b64 and len(b64) > 20
    assert mime.startswith("image/")


def test_real_corrupt_and_empty_images_fail_gracefully(tmp_path):
    """0-byte and garbage-byte image files must fail cleanly in VisionAnalyzerTool._run(), never crash."""
    from distr.core.agent.tools.vision.vision_analyzer import VisionAnalyzerTool

    empty = tmp_path / "empty.png"
    empty.write_bytes(b"")
    with pytest.raises(ValueError):
        convert_image_to_base64(str(empty), convert_to_webp=True)

    corrupt = tmp_path / "corrupt.jpg"
    corrupt.write_bytes(b"not-a-real-jpeg-at-all")

    vtool = VisionAnalyzerTool()
    r_empty = vtool._run(prompt="Read this", file_path=str(empty))
    assert isinstance(r_empty, str) and "error" in r_empty.lower()
    r_corrupt = vtool._run(prompt="Read this", file_path=str(corrupt))
    assert isinstance(r_corrupt, str) and "error" in r_corrupt.lower()


@hyp_settings(max_examples=25, deadline=None)
@given(
    fname=st.sampled_from(
        [
            "routine 2026-12-29.md",
            "café notes.md",
            "my (draft) v2.txt",
            "table_with_pipes.md",
            "simple.csv",
        ]
    ),
    body=st.text(
        alphabet=st.characters(whitelist_categories=("Lu", "Ll", "Nd", "Zs", "Po")),
        min_size=5,
        max_size=200,
    ).filter(lambda s: s.strip()),
)
def test_real_file_operations_all_seven_ops_roundtrip(tmp_path_factory, fname, body):
    """Exercise ALL 7 real FileOperationsTool operations (create, read, list, find, copy, move, delete)."""
    root = tmp_path_factory.mktemp("all7ops")
    tool = FileOperationsTool()

    src = root / fname
    r_create = tool._run(operation="create", path=str(src), content=body)
    assert "error" not in r_create.lower(), f"create failed: {r_create}"
    assert src.is_file()

    r_read = tool._run(operation="read", path=str(src))
    assert body.strip()[:20] in r_read

    r_list = tool._run(operation="list", path=str(root))
    assert fname in r_list

    r_find = tool._run(operation="find", path=str(root), filename=fname.split()[0])
    assert fname in r_find

    copied = root / f"copy_{fname}"
    r_copy = tool._run(operation="copy", path=str(src), destination=str(copied))
    assert "error" not in r_copy.lower(), f"copy failed: {r_copy}"
    assert copied.is_file()

    moved = root / f"moved_{fname}"
    r_move = tool._run(operation="move", path=str(copied), destination=str(moved))
    assert "error" not in r_move.lower(), f"move failed: {r_move}"
    assert moved.is_file() and not copied.exists()

    # Delete a single file (safety guardrail may refuse without UI confirmation; must never crash!)
    r_del = tool._run(operation="delete", path=str(moved))
    assert isinstance(r_del, str) and len(r_del) > 0


def test_real_document_extractor_and_converter_and_pdf_edge_cases(tmp_path):
    """DocumentExtractorTool, ConvertDocumentTool, and PDFPageExtractorTool on real & corrupt files."""
    md_file = tmp_path / "routine.md"
    md_file.write_text("# Routine\n\n| Time | Activity |\n|---|---|\n| 06:00 | Run |\n", encoding="utf-8")

    extractor = DocumentExtractorTool()
    ext_res = extractor._run(file_path=str(md_file))
    assert isinstance(ext_res, str) and "06:00" in ext_res

    missing_res = extractor._run(file_path=str(tmp_path / "nope.pdf"))
    assert isinstance(missing_res, str) and ("error" in missing_res.lower() or "not found" in missing_res.lower())

    corrupt_pdf = tmp_path / "corrupt.pdf"
    corrupt_pdf.write_bytes(b"%PDF-1.4\ncorrupt garbage")
    pdf_tool = PDFPageExtractorTool()
    pdf_res = pdf_tool._run(pdf_name=str(corrupt_pdf), page_number=1)
    assert isinstance(pdf_res, str) and len(pdf_res) > 0

    conv = ConvertDocumentTool()
    conv_res = conv._run(source_path=str(md_file), target_format="html", output_path=str(tmp_path / "routine.html"))
    assert isinstance(conv_res, str) and len(conv_res) > 0


def test_real_mobile_life_and_spreadsheet_surgeon_roundtrip(tmp_path):
    """Real .vcf contact card, .ics calendar invite, and .xlsx receipt ledger + SpreadsheetSurgeon."""
    mobile = MobileLifeTool()

    vcf_path = tmp_path / "contact.vcf"
    r_vcf = json.loads(
        mobile._run(
            action="vcard",
            full_name="Paul Test",
            phone="+27821234567",
            email="paul@example.com",
            output_path=str(vcf_path),
        )
    )
    assert r_vcf["ok"] is True and vcf_path.is_file()
    assert "BEGIN:VCARD" in vcf_path.read_text(encoding="utf-8")

    ics_path = tmp_path / "meeting.ics"
    r_ics = json.loads(
        mobile._run(
            action="ics",
            summary="Gym Roof Inspection",
            start_iso="2026-12-30T09:00:00+02:00",
            location="Plumstead, Cape Town",
            output_path=str(ics_path),
        )
    )
    assert r_ics["ok"] is True and ics_path.is_file()
    assert "BEGIN:VCALENDAR" in ics_path.read_text(encoding="utf-8")

    ledger = tmp_path / "DecisionsExpenses.xlsx"
    r_rec = json.loads(
        mobile._run(
            action="receipt",
            vendor="Builders Warehouse",
            date_str="2026-12-29",
            total=1499.50,
            vat=195.59,
            category="Hardware",
            ledger_path=str(ledger),
        )
    )
    assert r_rec.get("ok") is True and ledger.is_file()

    surgeon = SpreadsheetSurgeonTool()
    inspect_res = surgeon._run(action="inspect", input_path=str(ledger))
    assert isinstance(inspect_res, str) and ("Builders Warehouse" in inspect_res or "ok" in inspect_res.lower())


def test_real_send_file_to_telegram_guardrails(tmp_path):
    """SendFileToTelegramTool must enqueue valid files on Telegram turns and reject missing files."""
    eq = Queue()
    tool = SendFileToTelegramTool(event_queue=eq)

    img = make_real_routine_png(tmp_path / "routine_shot.png")
    res_ok = tool._run(
        file_path=str(img),
        is_telegram_request=True,
        last_user_message="send this image to telegram",
    )
    assert "error" not in res_ok.lower()
    assert not eq.empty()

    res_missing = tool._run(
        file_path=str(tmp_path / "does_not_exist.png"),
        is_telegram_request=True,
        last_user_message="send this image to telegram",
    )
    assert "not found" in res_missing.lower() or "error" in res_missing.lower() or "could not" in res_missing.lower()
