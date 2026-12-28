"""Offline 10-scenario adversarial desktop benchmark suite adapted from Opensky's `docs/desktop-benchmarks.md` (MIT)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Optional

from distr.core.agent.services.live.flight_plan import FlightPlanManager
from distr.core.agent.services.live.flight_template_recorder import (
    FlightTemplate,
    FlightTemplateLesson,
    FlightTemplateReplayer,
    FlightTemplateStep,
    NativeControlSnapshot,
    NativeDesktopSnapshot,
    NativeStateCondition,
)


@dataclass
class _SimDesktop:
    page: int = 1
    preview_checked: Optional[bool] = False
    preview_ignores_click: bool = False
    button_fails_ack: bool = False
    duplicate_next: bool = False
    duplicate_next_after_preview: bool = False
    truncated: bool = False
    app_owner: str = "ReportApp"
    window_id: str = "win-1"
    generation: int = 1
    latest_generation: int = 1
    interrupted: bool = False
    extra_controls: int = 0
    control_offset: tuple[int, int] = (0, 0)
    page2_state_missing: bool = False
    clicks_received: list[str] = field(default_factory=list)

    def snapshot(self) -> NativeDesktopSnapshot:
        ox, oy = self.control_offset
        ctrls: list[NativeControlSnapshot] = []
        for i in range(self.extra_controls):
            ctrls.append(NativeControlSnapshot(label=f"Item {i}", role="button", x=20 + i, y=20))
        ctrls.extend(
            [
                NativeControlSnapshot(
                    label="Page 1",
                    role="tab",
                    x=40 + ox,
                    y=40 + oy,
                    selected=(self.page == 1),
                ),
                NativeControlSnapshot(
                    label="Page 2",
                    role="tab",
                    x=120 + ox,
                    y=40 + oy,
                    selected=None if self.page2_state_missing else (self.page == 2),
                ),
                NativeControlSnapshot(
                    label="Preview",
                    role="checkbox",
                    x=60 + ox,
                    y=120 + oy,
                    checked=self.preview_checked,
                ),
                NativeControlSnapshot(label="Next", role="button", x=220 + ox, y=220 + oy),
            ]
        )
        if self.duplicate_next:
            ctrls.append(NativeControlSnapshot(label="Next", role="button", x=320 + ox, y=220 + oy))
        return NativeDesktopSnapshot(
            generation=self.generation,
            app_owner=self.app_owner,
            window_id=self.window_id,
            controls=tuple(ctrls),
            truncated=self.truncated,
            frame_sha256="sha-identical",
        )

    def dispatch(self, action: str, ctrl: Optional[NativeControlSnapshot], _text: str) -> bool:
        if action != "click" or ctrl is None:
            return True
        self.clicks_received.append(ctrl.label)
        if self.button_fails_ack:
            return False
        if ctrl.label == "Preview":
            if not self.preview_ignores_click and self.preview_checked is not None:
                self.preview_checked = True
                if self.duplicate_next_after_preview:
                    self.duplicate_next = True
            return True
        if ctrl.label == "Next":
            self.page = 2
            return True
        return True

    def make_replayer(
        self,
        *,
        approve_fn: Optional[Callable[[str, NativeControlSnapshot], bool]] = None,
    ) -> FlightTemplateReplayer:
        return FlightTemplateReplayer(
            snapshot_fn=self.snapshot,
            latest_generation_fn=lambda: self.latest_generation,
            approve_fn=approve_fn or (lambda _lbl, _c: True),
            dispatch_fn=self.dispatch,
            interrupted_fn=lambda: self.interrupted,
        )


def test_bench_01_advance_from_page1_then_retry_from_page2_no_double_click() -> None:
    """Scenario 1: Advance from Page 1, then retry from Page 2 -> only first run clicks Next."""
    sim = _SimDesktop(page=1)
    tpl = FlightTemplate(
        name="advance",
        steps=(
            FlightTemplateStep(
                action="click",
                target="Next",
                skip_if=NativeStateCondition("Page 2", "selected"),
                expect_after=NativeStateCondition("Page 2", "selected"),
            ),
        ),
    )
    r1 = sim.make_replayer().replay(tpl)
    assert r1.ok is True and r1.clicks_sent == ("Next",) and sim.page == 2

    r2 = sim.make_replayer().replay(tpl)
    assert r2.ok is True and r2.clicks_sent == () and sim.page == 2
    assert sim.clicks_received == ["Next"]


def test_bench_02_checkbox_missing_state_and_ignored_click() -> None:
    """Scenario 2: Check Preview, block on missing state, and halt if checkbox ignores click."""
    tpl = FlightTemplate(
        name="check-preview",
        steps=(
            FlightTemplateStep(
                action="click",
                target="Preview",
                skip_if=NativeStateCondition("Preview", "checked"),
                expect_after=NativeStateCondition("Preview", "checked"),
            ),
            FlightTemplateStep(action="click", target="Next"),
        ),
    )

    # Normal success
    sim_ok = _SimDesktop(preview_checked=False)
    r_ok = sim_ok.make_replayer().replay(tpl)
    assert r_ok.ok is True and sim_ok.clicks_received == ["Preview", "Next"]

    # Missing native checked state prevents click
    sim_missing = _SimDesktop(preview_checked=None)
    r_miss = sim_missing.make_replayer().replay(tpl)
    assert r_miss.ok is False and sim_missing.clicks_received == []

    # Checkbox ignores click -> stops before Next
    sim_ignored = _SimDesktop(preview_checked=False, preview_ignores_click=True)
    r_ign = sim_ignored.make_replayer().replay(tpl)
    assert r_ign.ok is False and sim_ignored.clicks_received == ["Preview"]
    assert "post_state_unmet" in r_ign.reason


def test_bench_03_unique_after_128_vs_duplicate_vs_truncated() -> None:
    """Scenario 3: Unique control after 128 others passes; duplicate or truncated scan aborts."""
    tpl = FlightTemplate(name="click-next", steps=(FlightTemplateStep(action="click", target="Next"),))

    sim_128 = _SimDesktop(extra_controls=128)
    assert sim_128.make_replayer().replay(tpl).ok is True

    sim_dup = _SimDesktop(extra_controls=128, duplicate_next=True)
    r_dup = sim_dup.make_replayer().replay(tpl)
    assert r_dup.ok is False and "ambiguous" in r_dup.reason and sim_dup.clicks_received == []

    sim_trunc = _SimDesktop(extra_controls=128, truncated=True)
    r_trunc = sim_trunc.make_replayer().replay(tpl)
    assert r_trunc.ok is False and "truncated" in r_trunc.reason and sim_trunc.clicks_received == []


def test_bench_04_drift_during_approval_blocks_input() -> None:
    """Scenario 4: Page change, duplicate label, missing tab state, or app switch during approval blocks click."""
    tpl = FlightTemplate(
        name="guarded-next",
        steps=(
            FlightTemplateStep(
                action="click",
                target="Next",
                skip_if=NativeStateCondition("Page 2", "selected"),
            ),
        ),
    )

    for mutation in ("page_change", "duplicate", "missing_state", "app_switch"):
        sim = _SimDesktop(page=1)

        def _approve_with_drift(_lbl: str, _c: NativeControlSnapshot, m: str = mutation) -> bool:
            if m == "page_change":
                sim.page = 2
            elif m == "duplicate":
                sim.duplicate_next = True
            elif m == "missing_state":
                sim.page2_state_missing = True
            elif m == "app_switch":
                sim.app_owner = "OtherApp"
            return True

        res = sim.make_replayer(approve_fn=_approve_with_drift).replay(tpl)
        assert res.ok is False, f"Expected drift {mutation} to abort"
        assert sim.clicks_received == [], f"No click should land after {mutation}"


def test_bench_05_decline_stop_or_takeover_sends_zero_input() -> None:
    """Scenario 5: Declining approval or interrupting sends zero clicks."""
    tpl = FlightTemplate(name="next", steps=(FlightTemplateStep(action="click", target="Next"),))

    sim_decline = _SimDesktop()
    r_dec = sim_decline.make_replayer(approve_fn=lambda _l, _c: False).replay(tpl)
    assert r_dec.ok is False and sim_decline.clicks_received == []

    sim_stop = _SimDesktop(interrupted=True)
    r_stop = sim_stop.make_replayer().replay(tpl)
    assert r_stop.ok is False and sim_stop.clicks_received == []


def test_bench_06_unacknowledged_button_pauses_after_one_click() -> None:
    """Scenario 6: Button receives click but fails to acknowledge -> 1 click delivered, replay pauses."""
    sim = _SimDesktop(button_fails_ack=True)
    tpl = FlightTemplate(
        name="two-step",
        steps=(
            FlightTemplateStep(action="click", target="Preview"),
            FlightTemplateStep(action="click", target="Next"),
        ),
    )
    res = sim.make_replayer().replay(tpl)
    assert res.ok is False and res.status == "paused"
    assert sim.clicks_received == ["Preview"]
    assert "action_not_acknowledged" in res.reason


def test_bench_07_superseded_capture_with_identical_pixels_aborts() -> None:
    """Scenario 7: Delayed action using a superseded capture (even with identical pixels) stops before review."""
    sim = _SimDesktop(generation=1, latest_generation=2)
    tpl = FlightTemplate(name="next", steps=(FlightTemplateStep(action="click", target="Next"),))
    res = sim.make_replayer().replay(tpl)
    assert res.ok is False and res.reason == "superseded_capture"
    assert res.approvals_requested == () and sim.clicks_received == []


def test_bench_08_and_09_learned_template_moved_controls_and_missing_param() -> None:
    """Scenarios 8 & 9: Learned 2-click template uses placeholders, survives moved controls, and rejects missing param."""
    lesson = FlightTemplateLesson("daily-report")
    assert lesson.record_step({"verb": "click", "target": "Preview", "x": 60, "y": 120}) is True
    assert lesson.record_step({"verb": "click", "target": "Next", "x": 220, "y": 220}) is True
    tpl = lesson.build()
    assert tpl is not None
    assert tpl.required_placeholders() == ("control", "control2")

    mgr = FlightPlanManager()
    saved = mgr.save_template(tpl)
    assert saved["ok"] is True

    # Scenario 9: Missing second parameter aborts before first approval or click
    sim_missing = _SimDesktop()
    r_miss = mgr.replay_template("daily-report", replayer=sim_missing.make_replayer(), params={"control": "Preview"})
    assert r_miss.ok is False and r_miss.status == "refused"
    assert r_miss.approvals_requested == () and sim_missing.clicks_received == []

    # Scenario 8: Controls moved by (+150, +90) -> resolves by live name and succeeds
    sim_moved = _SimDesktop(control_offset=(150, 90))
    r_moved = mgr.replay_template(
        "daily-report",
        replayer=sim_moved.make_replayer(),
        params={"control": "Preview", "control2": "Next"},
    )
    assert r_moved.ok is True
    assert r_moved.approvals_requested == ("Preview", "Next")
    assert sim_moved.clicks_received == ["Preview", "Next"]


def test_bench_10_second_next_appears_after_preview_halts_on_page1() -> None:
    """Scenario 10: Second Next appears right after Preview is clicked -> Preview succeeds, ambiguity halts on Page 1."""
    sim = _SimDesktop(page=1, preview_checked=False, duplicate_next_after_preview=True)
    tpl = FlightTemplate(
        name="preview-then-next",
        steps=(
            FlightTemplateStep(action="click", target="Preview"),
            FlightTemplateStep(action="click", target="Next"),
        ),
    )
    res = sim.make_replayer().replay(tpl)
    assert res.ok is False and res.status == "paused"
    assert "ambiguous" in res.reason
    assert sim.clicks_received == ["Preview"]
    assert sim.page == 1
