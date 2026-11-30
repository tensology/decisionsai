"""Spec 03 closeout using synthetic evidence, receipts, clocks and delivery mocks."""
import hashlib
import json
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from distr.core.mempalace.selfimprove import config, review, review_gates, review_sources, review_window
from distr.core.kanban import validation
from tests.core.test_ticket_validation import evidence


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("DEBUG", "true")
    monkeypatch.delenv("DECISIONS_SELFIMPROVE_REVIEW", raising=False)
    monkeypatch.setattr(review_gates, "_trusted_repository", lambda packet: "/synthetic/repo")


def finding():
    return {"category": "errors", "title": "errors", "severity": 3, "count": 1,
            "evidence": ["fixture:1"], "suggested_fix": "Inspect the failed check", "file_hints": ["check.py"]}


@pytest.mark.parametrize("receipt,expected_sends", [(True, 1), (False, 2), (None, 1)])
def test_uncertain_delivery_reconciles_before_retry(tmp_path, receipt, expected_sends):
    sends, lookups = [], []
    options = dict(dry_run=False, ledger_path=tmp_path / "ledger.json",
                   notify=lambda text, meta: sends.append(meta["id"]) or (None if len(sends) == 1 else True),
                   post_incoming=lambda *args: True)
    first = review.mirror_proposals("2026-11-29", [finding()], **options)
    assert first[0]["settled"] is False
    second = review.mirror_proposals("2026-11-29", [finding()],
                                    reconcile=lambda meta: lookups.append(meta["id"]) or receipt, **options)
    assert len(sends) == expected_sends and lookups == [sends[0]]
    assert second[0]["settled"] is (receipt is not None)
    assert second[0]["mirrored"] is (receipt is not None)


@pytest.mark.parametrize("saved_receipt,expected_sends", [(False, 2), (True, 1)])
def test_default_reconciliation_retries_only_unreceipted_proposal(tmp_path, saved_receipt, expected_sends):
    sends = []
    def notify(text, metadata):
        sends.append(metadata["id"])
        if saved_receipt:
            metadata["receipt"] = {"telegram_message_id": 7, "telegram_chat_id": "fixture-owner"}
        return None if len(sends) == 1 else True
    options = dict(dry_run=False, ledger_path=tmp_path / "ledger.json", notify=notify,
                   post_incoming=lambda *args: True)
    assert not review.mirror_proposals("2026-11-29", [finding()], **options)[0]["settled"]
    assert review.mirror_proposals("2026-11-29", [finding()], **options)[0]["settled"]
    assert len(sends) == expected_sends


@pytest.mark.parametrize("saved_receipt,expected_sends", [(False, 2), (True, 1)])
def test_pending_proposal_reconciles_on_later_day_without_new_findings(tmp_path, saved_receipt, expected_sends):
    sends, incoming = [], []
    def notify(text, metadata):
        sends.append((text, metadata["id"]))
        if saved_receipt:
            metadata["receipt"] = {"telegram_message_id": 7, "telegram_chat_id": "fixture-owner"}
        return None if len(sends) == 1 else True
    options = dict(dry_run=False, ledger_path=tmp_path / "ledger.json", notify=notify,
                   post_incoming=lambda payload, key: incoming.append(key) or True)
    first = review.mirror_proposals("2026-11-28", [finding()], **options)
    assert not first[0]["settled"]
    recovered = review.mirror_proposals("2026-11-29", [], **options)
    assert recovered[0]["settled"] and recovered[0]["id"] == first[0]["id"]
    assert len(sends) == expected_sends and len(incoming) == 1
    assert all("2026-11-28" in text and identity == first[0]["id"] for text, identity in sends)
    record = json.loads(options["ledger_path"].read_text())[first[0]["id"]]
    assert record["day"] == "2026-11-28"
    assert review.mirror_proposals("2026-11-30", [], **options) == []


def _canonical_commands(directory, packet):
    packet["contract"]["environment_read_urls"] = {"dev": "https://synthetic.invalid/version"}
    commands = {
        "G2": [sys.executable, "scripts/enforce_3_revert_test.py", "/synthetic/repo",
               packet["base_commit"], packet["head_commit"], "--test-cmd", "pytest {tests}",
               "--named-test", "tests/test_fix.py::test_fix"],
        "G3": [sys.executable, "scripts/enforce_4_live_deploy.py", "/synthetic/repo", "dev",
               "--url", "https://synthetic.invalid/version", "--fix-commit", packet["head_commit"], "--accept-descendant"],
    }
    for gate, command in commands.items():
        packet["checker"]["runs"][gate] = validation.record_checker_run(
            directory, shlex.join(command), subprocess.CompletedProcess([], 0, "{}", ""), "check-73")


@pytest.mark.parametrize("lane", ["QA", "Complete"])
def test_previous_day_canonical_evidence_replays_all_gates(evidence, monkeypatch, lane):
    directory, packet, persist, _ = evidence
    _canonical_commands(directory, packet)
    persist()
    before = {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in directory.iterdir()}
    calls = []
    def script(name, arguments, timeout, **kwargs):
        assert kwargs["directory"] != directory
        calls.append((name, arguments))
        return "pass"
    monkeypatch.setattr(review_gates, "_script", script)
    reproductions = []
    monkeypatch.setattr(review_gates, "_reproduce", lambda *args: reproductions.append(args) or "pass")
    window = review_window.previous_day("2026-01-02T06:00:00+02:00")
    events = review_sources.read_lane_changes(window, rows=[
        {"id": 1, "ticket_id": 335, "to_lane": lane, "created_at": "2026-01-01T08:00:00+00:00"},
        {"id": 2, "ticket_id": 333, "to_lane": lane, "created_at": "2025-12-31T08:00:00+00:00"},
    ])
    results = review_gates.review(events, config.root())
    assert [(r["gate"], r["result"]) for r in results] == [("G2", "pass"), ("G3", "pass"), ("G4", "pass")]
    assert [name for name, _ in calls] == ["enforce_3_revert_test.py", "enforce_1_ancestry.py",
                                         "enforce_4_live_deploy.py", "enforce_5_claims.py"]
    assert calls[0][1][-2:] == ["--named-test", "tests/test_fix.py::test_fix"]
    assert len(reproductions) == 1
    assert {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in directory.iterdir()} == before


def test_replay_rejects_changed_canonical_receipt(evidence):
    directory, packet, _, _ = evidence
    _canonical_commands(directory, packet)
    (directory / packet["checker"]["runs"]["G2"]["file"]).write_text("{}")
    assert "tests" not in review_gates._replay_config(directory, packet)


@pytest.mark.parametrize("checker", ["deepseek", "ollama"])
def test_checker_routing_reads_false_pass_counters(checker):
    from distr.core.project_cli_backends import model_policy
    config.root().mkdir(parents=True)
    def choose():
        return model_policy.select_checker_model({}, worker_provider="openai")["model_provider"]
    config.review_state_file().write_text(json.dumps({"false_passes_by_checker": {
        checker: model_policy.CHECKER_FALSE_PASS_THRESHOLD - 1}}))
    assert choose() == "ollama"
    config.review_state_file().write_text(json.dumps({"false_passes_by_checker": {
        checker: model_policy.CHECKER_FALSE_PASS_THRESHOLD}}))
    assert choose() == "anthropic"


def test_self_review_outputs_use_shared_secret_sanitizer(tmp_path):
    from distr.core.secret_redaction import redact_stop_report
    assert review.redact_stop_report is redact_stop_report
    row = finding()
    row["suggested_fix"] = "password=synthetic-private-value email=fixture@example.invalid"
    paths = review.write_outputs("2026-11-29", review_window.previous_day("2026-11-30T06:00:00+02:00"),
                                 {}, [row], [], "heuristic", dry_run=True)
    for path in paths:
        text = path.read_text()
        assert "synthetic-private-value" not in text and "fixture@example.invalid" not in text
        assert "[REDACTED]" in text


def test_debug_schedule_and_on_demand_share_gate(monkeypatch):
    from distr.core.agent.tool_intents import forced_tool_names_for_text
    monkeypatch.setattr(review, "_run", lambda *args, **kwargs: {"ran": True})
    monkeypatch.setenv("DEBUG", "false")
    assert review.run(now="2026-11-30T04:00:00Z", scheduled=True).get("skipped")
    assert review.run().get("skipped")
    monkeypatch.setenv("DEBUG", "true")
    assert review.run(now="2026-11-30T03:59:00Z", scheduled=True).get("skipped")
    assert review.run(now="2026-11-30T04:00:00Z", scheduled=True) == {"ran": True}
    assert review.run(now="2026-11-30T04:30:00Z", scheduled=True).get("skipped")
    assert review.run(now="2026-11-30T12:00:00Z") == {"ran": True}
    assert "self_review" in forced_tool_names_for_text("review yourself")
    template = Path("distr/core/mempalace/resources/launchd/com.tensology.decisions-selfimprove-review.plist.template").read_text()
    assert "<string>--scheduled</string>" in template and "<key>StartInterval</key><integer>300</integer>" in template
