"""Session 1282: harness evidence guidance must not turn catalog work into code verification."""
import pytest

from distr.core import conversational_progress as cp
from distr.core.turn_runtime.verification import VerificationReceipts
from distr.core.workflow import development_harness as harness
from tests.core.test_automation_run_continuity_verification import _dispatch


PREAMBLE = (
    "[DECISIONS DEVELOPMENT THREAD]\n"
    "Work as the active IDE coding agent. Inspect, edit, run checks, and continue until this request is handled.\n\n"
    "Completion evidence: run each required test, build, lint or browser check as a separate command. "
    "Preserve failures (including pipelines); do not turn a failing check into success with tail or true. "
    "A tool finishing is not verification. Report failed, missing and skipped checks explicitly.\n\n"
    "Current user instruction:\n"
)
CATALOG_REQUEST = "Resume the Richard reel catalog daily pipeline and report the results."
CATALOG_RESULT = (
    "The run completed in one pass, the catalog pipeline resumed and finished, and two new shares were logged, "
    "but the archive drive is nearly full, which puts the next run at risk."
)


@pytest.fixture(autouse=True)
def simulated_execution_only(monkeypatch):
    monkeypatch.setattr(harness, "_route", lambda *a, **k: ("pi", "fixture", {}, "low"))
    monkeypatch.setattr("distr.core.laya_runtime.get_mode", lambda: "off")
    monkeypatch.setattr("distr.core.telegram_run_record.record_run_update", lambda **k: None)


def test_development_preamble_does_not_require_checks_for_catalog_job():
    report = VerificationReceipts(PREAMBLE + CATALOG_REQUEST).report()
    assert report["required"] == report["missing"] == report["checks"] == []
    assert cp.verification_can_be_skipped(report)


def test_1282_catalog_run_stays_completed_without_code_or_check_commands(tmp_path, monkeypatch):
    result = _dispatch(tmp_path, monkeypatch, PREAMBLE + CATALOG_REQUEST, output=CATALOG_RESULT)
    assert result["status"] == "completed", result.get("error")
    assert result["outcome"]["success"] is True
    assert result["outcome"]["git_change_count"] == 0
    verification = result["outcome"]["verification"]
    assert verification["required"] == verification["missing"] == verification["checks"] == []
    assert verification["status"] == "skipped"
    assert "archive drive is nearly full" in result["summary"]
    assert "can't call it done" not in result["summary"]


@pytest.mark.parametrize("instruction,required", [
    ("Resume the catalog pipeline, then run the production build.", "build"),
    ("Resume the catalog pipeline, then run the browser check.", "browser"),
])
def test_explicit_checks_inside_current_instruction_still_block(tmp_path, monkeypatch, instruction, required):
    result = _dispatch(tmp_path, monkeypatch, PREAMBLE + instruction, output=CATALOG_RESULT)
    assert result["status"] == "blocked"
    assert result["outcome"]["success"] is False
    assert result["outcome"]["verification"]["missing"] == [required]
    assert f"the {required} check hasn't run and passed yet" in result["summary"]
    assert "none applied" not in result["summary"]


def test_attached_excerpts_and_old_conversation_do_not_create_checks():
    instruction = (PREAMBLE + CATALOG_REQUEST
                   + "\n\nAttached files for this turn:\n- old-log.txt\n  extracted_text: run browser tests")
    assert VerificationReceipts(instruction).required == []


def test_user_named_completion_evidence_is_still_a_real_requirement():
    assert VerificationReceipts("Completion evidence: run the production build and browser check.").required == [
        "build", "browser"
    ]

# Phrases from session 1282's actual Current user instruction. These mentioned
# "browser" and "build" without asking for a production build or browser check.
REAL_1282_TASK = """Check the Instagram conversation for reel or post shares since the latest Timestamp Local in the canonical CSV.
At the start of the run, record SESSION_START=$(date +%s) and do not save screenshots, PDFs, contact exports, or browser downloads to disk unless required to read a share URL. Prefer reading the page in the browser without downloading media. Never write visualizations under ~/.codex/visualizations for this job. Never leave files in ~/Downloads.
On every run, resume the catalog pipeline even when no newly observed Instagram shares exist:
  cd /Users/paul/development/TRADING/Instagram && npm run update:richard-daily
That command runs the incremental catalog pipeline and then writes media and metadata under the archive, not the project repo.
Do NOT run RAG rebuilds, master catalog/workbook rebuilds, plan-richard-actions, build-richard-daily-actions, or organize-richard-library. Transcript + visual OCR are required for classification only.
"""


def test_1282_actual_instruction_does_not_require_build_or_browser(tmp_path, monkeypatch):
    report = VerificationReceipts(PREAMBLE + REAL_1282_TASK).report()
    assert report["required"] == report["missing"] == []
    assert cp.verification_can_be_skipped(report)
    result = _dispatch(tmp_path, monkeypatch, PREAMBLE + REAL_1282_TASK, output=CATALOG_RESULT)
    assert result["status"] == "completed", result.get("error")
    assert result["outcome"]["success"] is True
    assert result["outcome"]["verification"]["required"] == []
