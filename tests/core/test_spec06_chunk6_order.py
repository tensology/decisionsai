"""Capture chronology uses actual timezone-aware instants, including equal stamps."""
import pytest

from distr.core.kanban import validation
from tests.core.test_ticket_validation import evidence


@pytest.mark.parametrize(("before", "after", "passes"), [
    ("2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00", True),
    ("2026-01-01T00:00:00+00:00", "2026-01-01T00:00:01+00:00", True),
    ("2026-01-01T00:00:01+00:00", "2026-01-01T00:00:00+00:00", False),
    ("2026-01-01T01:00:00+02:00", "2026-01-01T00:00:00+00:00", True),
    ("2026-01-01T00:00:00+00:00", "2026-01-01T01:00:00+02:00", False),
    ("2026-01-01T00:00:00", "2026-01-01T00:00:00+00:00", False),
])
def test_reproduction_capture_order(evidence, before, after, passes):
    root, packet, persist, receipt = evidence
    packet["contract"]["visual"] = False
    packet["proof"]["before_reproduction"]["captured_at_utc"] = before
    packet["proof"]["after_reproduction"]["captured_at_utc"] = after
    if passes:
        validation._g2(root, packet)
    else:
        with pytest.raises(ValueError, match="capture"):
            validation._g2(root, packet)


@pytest.mark.parametrize("receipt_kind", ["reproduction", "verification"])
def test_visual_capture_cannot_predate_successful_evidence(evidence, receipt_kind):
    root, packet, persist, receipt = evidence
    later = "2026-01-01T00:00:01+00:00"
    if receipt_kind == "reproduction":
        packet["proof"]["after_reproduction"]["captured_at_utc"] = later
    else:
        original = validation._receipt(root, packet["proof"]["revert_check"], "revert_test")
        packet["proof"]["revert_check"] = receipt(**{**original, "timestamp_utc": later})
    with pytest.raises(ValueError, match="visual capture predates"):
        validation._g2(root, packet)


@pytest.mark.parametrize(("capture", "passes"), [
    ("2026-01-01T02:00:00+02:00", True),
    ("2026-01-01T01:00:00+02:00", False),
])
def test_visual_capture_compares_instants_with_verification(evidence, capture, passes):
    root, packet, persist, receipt = evidence
    packet["proof"]["captures"][0]["captured_at_utc"] = capture
    if passes:
        validation._g2(root, packet)
    else:
        with pytest.raises(ValueError, match="visual capture predates"):
            validation._g2(root, packet)


def test_visual_capture_cannot_predate_landed_read(evidence):
    root, packet, persist, receipt = evidence
    original = validation._receipt(root, packet["landed"]["environment_reads"]["dev"], "live_deploy")
    packet["landed"]["environment_reads"]["dev"] = receipt(
        **{**original, "read_at_utc": "2026-01-01T00:00:01+00:00"},
    )
    with pytest.raises(ValueError, match="visual capture predates the landed"):
        validation._g3(root, packet)
