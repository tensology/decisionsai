"""Read-only findings do not need landing evidence and cannot claim deployment."""
import hashlib
import json

import pytest

from distr.core.kanban import validation
from distr.core.mempalace.selfimprove import review_gates
from tests.core.test_enforcement_scripts import run_script
from tests.core.test_ticket_validation import evidence


@pytest.mark.parametrize("live", [False, True])
def test_readonly_claims_script_omits_ancestry_and_refuses_live(tmp_path, live):
    report, run = tmp_path / "report.json", tmp_path / "run.json"
    report.write_text(json.dumps({"status": "complete", "items": [{"id": "1", "state": "done", "live": live}]}))
    run.write_text(json.dumps({"run_status": "completed"}))
    output = run_script(5, (report, "-", "-", run, "--read-only"), 1 if live else 0)
    assert output["input_sha256"]["ancestry"] is None
    assert output["contradictions"] == ([{"id": 1, "rule": "read_only_cannot_claim_live"}] if live else [])
    assert run_script(5, (report, "-", "-", run), 2)["result"] == "blocked"


def test_readonly_report_gate_and_replay_need_no_landing_evidence(evidence, monkeypatch):
    root, packet, persist, receipt = evidence
    packet["contract"].update(read_only=True, land_on=[])
    packet.pop("landed")
    inputs = packet["report"]["inputs"]
    inputs.pop("ancestry")
    inputs.pop("deploy")
    contents = json.dumps({"status": "complete", "criteria": json.loads((root / inputs["claims"]["file"]).read_bytes())["criteria"],
                           "items": [{"id": "1", "state": "done", "live": False}]}).encode()
    (root / inputs["claims"]["file"]).write_bytes(contents)
    inputs["claims"]["sha256"] = hashlib.sha256(contents).hexdigest()
    report = validation.render_report(json.loads(contents)).encode()
    reference = packet["report"]["artifact"]
    (root / reference["file"]).write_bytes(report)
    reference["sha256"] = hashlib.sha256(report).hexdigest()
    packet["report"]["claims_check"] = receipt(
        "claims", run_status="completed", contradictions=[],
        input_sha256={**{key: ref["sha256"] for key, ref in inputs.items()}, "ancestry": None, "deploy": None},
    )
    validation._g4(root, packet)
    calls = []

    def script(name, paths, *args, **kwargs):
        calls.append((name, paths))
        return "pass"

    monkeypatch.setattr(review_gates, "_script", script)
    assert review_gates._g4(root, packet, {}) == "pass"
    assert calls[0][0] == "enforce_5_claims.py"
    assert calls[0][1][1:3] == ["-", "-"]
    assert calls[0][1][-1] == "--read-only"
    packet["contract"]["read_only"] = False
    with pytest.raises(validation.EvidenceMissing, match="ancestry"):
        validation._claims_inputs(root, packet)
