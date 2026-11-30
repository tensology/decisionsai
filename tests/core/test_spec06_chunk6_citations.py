"""Resolve independent verdict quotes against the actual recorded artifacts."""

import pytest

from distr.core.kanban import validation
from tests.core.test_ticket_validation import evidence


def test_digest_bound_exact_quotes_pass_g5(evidence):
    directory, packet, _, _ = evidence
    validation._g5(directory, packet)


@pytest.mark.parametrize("problem", ["declaration", "empty_quote", "absent_quote", "tampered", "no_file", "wrong_gate"])
def test_unresolved_or_changed_citations_never_pass(evidence, problem):
    directory, packet, _, _ = evidence
    citations = packet["checker"]["citations"]
    citation = citations["G2"]
    if problem == "declaration":
        citations["G2"] = "quoted checker output"
    elif problem == "empty_quote":
        citation["quote"] = "  "
    elif problem == "absent_quote":
        citation["quote"] = "This claim does not appear in the recorded output."
    elif problem == "tampered":
        (directory / citation["artifact"]["file"]).write_text(citation["quote"] + " changed")
    elif problem == "no_file":
        (directory / citation["artifact"]["file"]).unlink()
    else:
        citations["G9"] = citations.pop("G2")
    with pytest.raises(ValueError):
        validation._g5(directory, packet)


@pytest.mark.parametrize("observable", ["works as expected", "Works as expected.", "  IT works as expected!  "])
def test_vague_result_explicitly_forbidden_by_g1_fails(evidence, observable):
    directory, packet, _, _ = evidence
    packet["contract"]["criteria"]["1"]["observable"] = observable
    with pytest.raises(ValueError, match="concrete observable result"):
        validation._g1(directory, packet)


def test_concrete_observable_remains_valid(evidence):
    directory, packet, _, _ = evidence
    validation._g1(directory, packet)


def test_gate_failure_surfaces_in_normal_packet_inspection(evidence):
    _, packet, persist, _ = evidence
    packet["checker"]["citations"]["G1"]["quote"] = "not in the artifact"
    persist()
    result = validation.inspect_ticket_validation(335)
    assert result["state"] == "failed" and result["stopped_at"] == "G5"
    assert "does not occur" in result["reason"]
