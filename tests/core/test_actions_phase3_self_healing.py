"""Phase 3 regression tests: 3-tier self-healing cascade, selector patch-back, parameters & Basejump dispatch."""

from __future__ import annotations

import json
import queue
from types import SimpleNamespace
from unittest.mock import MagicMock, patch


def test_self_healing_3_tier_cascade_and_selector_patch_back(tmp_path):
    from distr.core.actions.compiler import SemanticStep
    from distr.core.actions.self_healing import resolve_step_target

    step = SemanticStep(
        index=1,
        kind="click",
        summary="Click AXButton 'Send' in Slack",
        params={"x": 150, "y": 200, "button": "left"},
        context={
            "app": "Slack",
            "ax_role": "AXButton",
            "ax_title": "Send",
            "rel_x": 0.5,
            "rel_y": 0.25,
        },
    )

    # Tier 1: AX match wins immediately
    ocr_called = False

    def fake_ocr(label, ctx):
        nonlocal ocr_called
        ocr_called = True
        return (999, 999)

    r1 = resolve_step_target(step, ax_resolver=lambda ctx: (410, 320), ocr_resolver=fake_ocr)
    assert r1 is not None and r1.tier == "tier1_ax" and (r1.x, r1.y) == (410, 320)
    assert ocr_called is False

    # Tier 2a: AX miss -> OCR hit
    r2a = resolve_step_target(step, ax_resolver=lambda ctx: None, ocr_resolver=lambda lbl, ctx: (512, 280))
    assert r2a is not None and r2a.tier == "tier2_ocr" and (r2a.x, r2a.y) == (512, 280)

    # Tier 2b: AX + OCR miss -> window-relative calibrated projection on moved/resized window
    r2b = resolve_step_target(
        step,
        ax_resolver=lambda ctx: None,
        ocr_resolver=lambda lbl, ctx: None,
        window_bounds_lookup=lambda app: {"x": 200.0, "y": 100.0, "w": 800.0, "h": 400.0},
    )
    assert r2b is not None and r2b.tier == "tier2_window_rel"
    assert (r2b.x, r2b.y) == (600, 200)  # 200 + 0.5*800, 100 + 0.25*400

    # Tier 3: Vision self-heal patches .steps.json sidecar on disk
    sidecar = tmp_path / "send-1.steps.json"
    sidecar.write_text(json.dumps({"steps": [step.to_dict()]}), encoding="utf-8")

    r3 = resolve_step_target(
        step,
        ax_resolver=lambda ctx: None,
        ocr_resolver=lambda lbl, ctx: None,
        window_bounds_lookup=lambda app: None,
        vision_healer=lambda s: {"x": 777, "y": 444, "ax_title": "Send Now"},
        patch_file=sidecar,
    )
    assert r3 is not None and r3.tier == "tier3_healed" and r3.healed is True
    assert (r3.x, r3.y) == (777, 444)

    patched = json.loads(sidecar.read_text(encoding="utf-8"))
    assert patched["steps"][0]["params"]["x"] == 777
    assert patched["steps"][0]["params"]["y"] == 444
    assert patched["steps"][0]["context"]["ax_title"] == "Send Now"


def test_parse_action_invocation_and_parameter_substitution():
    from distr.core.actions.compiler import compile_recording
    from distr.core.actions.parameters import (
        apply_params_to_compiled,
        extract_template_params,
        parse_action_invocation,
    )

    name1, p1, bj1 = parse_action_invocation("send report with recipient=Sarah")
    assert name1 == "send report" and p1 == {"recipient": "Sarah"} and bj1 is False

    name2, p2, bj2 = parse_action_invocation("send report with Sarah")
    assert name2 == "send report" and p2 == {"_positional_0": "Sarah"} and bj2 is False

    name3, p3, bj3 = parse_action_invocation("open slack via basejump")
    assert name3 == "open slack" and p3 == {} and bj3 is True

    # Build a compiled action with {{recipient}} placeholder
    raw = {"01": {"type": "keyboard", "details": "Press x", "time_since_last_event": "0.01"}}
    compiled = compile_recording(raw, title="Send Report", action_id=1)
    compiled.steps[0].params["text"] = "Hello {{recipient}}"
    compiled.steps[0].summary = "Type 'Hello {{recipient}}'"
    compiled.steps[0].basejump_command = 'type "Hello {{recipient}}"'
    compiled.basejump_brief = "1. Type 'Hello {{recipient}}'"

    assert extract_template_params(compiled.steps) == ["recipient"]
    sub = apply_params_to_compiled(compiled, {"_positional_0": "Sarah"})
    assert sub.steps[0].params["text"] == "Hello Sarah"
    assert sub.basejump_commands == ['type "Hello Sarah"']
    assert "Hello Sarah" in sub.basejump_brief


def test_save_edited_steps_and_play_action_via_basejump(tmp_path):
    from distr.core.actions.basejump_bridge import build_basejump_handoff, save_edited_steps
    from distr.core.agent.tools.actions.play_action import PlayActionTool

    rec_dir = tmp_path / "recordings"
    rec_dir.mkdir()
    rec_file = rec_dir / "greet-11.json"
    rec_file.write_text(
        json.dumps({
            "01": {"type": "mouse", "details": "click, 100,100, left", "time_since_last_event": "0.01", "context": {"app": "Slack"}},
            "02": {"type": "mouse", "details": "release, 100,100, left", "time_since_last_event": "0.01"},
            "03": {"type": "keyboard", "details": "Press h", "time_since_last_event": "0.01"},
            "04": {"type": "keyboard", "details": "Press i", "time_since_last_event": "0.01"},
        }),
        encoding="utf-8",
    )

    action_obj = SimpleNamespace(
        id=11,
        title="greet",
        description="Greets someone in Slack",
        additional_trigger_words="[]",
        is_instruction=False,
        instruction_text=None,
        recording_filename="greet-11.json",
    )
    session = MagicMock()
    session.query.return_value.filter.return_value.first.return_value = action_obj

    with patch("distr.core.actions.basejump_bridge.get_session") as gs:
        gs.return_value.__enter__.return_value = session
        initial = build_basejump_handoff(11, recordings_dir=rec_dir)
        edited = list(initial["steps"])
        # Turn the typed step into a parameterized template
        for s in edited:
            if s["kind"] == "type":
                s["params"]["text"] = "Hi {{person}}!"
        saved = save_edited_steps(11, edited, recordings_dir=rec_dir)
        assert saved["template_params"] == ["person"]

        # PlayActionTool with "run action greet with Alex" hands off substituted prompt to Basejump
        q = queue.Queue()
        tool = PlayActionTool(event_queue=q)
        with patch("distr.core.agent.tools.actions.play_action.get_session") as play_gs:
            play_gs.return_value.__enter__.return_value = session
            with patch("distr.core.agent.tools.actions.play_action.RECORDINGS_DIR", str(rec_dir)):
                with patch(
                    "distr.core.actions.basejump_bridge.default_basejump_routine_roots",
                    return_value=[tmp_path / "routines"],
                ):
                    out = tool._run(text="run action greet with Alex", action_name="greet with Alex")

    assert "Basejump" in out
    evt, payload = q.get_nowait()
    assert evt == "send_text_input"
    assert "Hi Alex!" in payload["text"]
