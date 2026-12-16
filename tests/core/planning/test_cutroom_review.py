import io
import wave

import pytest

from distr.core.planning import cutroom_edit as edit, timeline_export as export
from tests.core.test_planning_workspace import plan_workspace_db  # noqa: F401
from tests.core.test_plan_conversation import respond, send, store  # noqa: F401


def test_caption_sidecar_respects_source_trim_and_chapter_end(tmp_path):
    media = tmp_path / "media"
    media.mkdir()
    (media / "a.vtt").write_text("WEBVTT\n\n00:00:01.000 --> 00:00:04.000\nHello\n")
    layer = dict(kind="captions", media_path="a.vtt", start=10, duration=1, source_start=2)
    sidecar = tmp_path / "program.vtt"
    assert export.write_caption_sidecar(sidecar, tmp_path, [layer], 20) == sidecar.name
    assert "00:00:10.000 --> 00:00:11.000\nHello" in sidecar.read_text()
    assert not export._collect_timed_overlays(tmp_path, visual_layers=[layer], project_folder=tmp_path,
                                              width=320, height=180, fps=25, ffmpeg=None)


def test_missing_composition_is_not_silently_dropped(tmp_path):
    with pytest.raises(ValueError, match="HyperFrame"):
        export._collect_timed_overlays(tmp_path, visual_layers=[dict(kind="hyperframe", slug="missing")],
                                       project_folder=tmp_path, width=320, height=180, fps=25, ffmpeg=None)


@pytest.mark.parametrize("answer", ['{"media_path":"other"}', '{"x":90}', '{"x":-10}', '{"x":true}', '{}'])
def test_rejects_unscoped_or_invalid_proposals(monkeypatch, answer):
    monkeypatch.setattr(edit, "load_settings_from_db", lambda: {})
    monkeypatch.setattr(edit.runtime, "create_stream", lambda *a, **k: [answer])
    fields = {"x": 10, "w": 30}
    with pytest.raises(ValueError):
        edit.propose(fields, "move right", "test", "test", {"board_name": "example"})
    assert fields == {"x": 10, "w": 30}


def test_proposal_changes_only_requested_selection(monkeypatch):
    monkeypatch.setattr(edit, "load_settings_from_db", lambda: {})
    monkeypatch.setattr(edit.runtime, "create_stream", lambda *a, **k: ['{"x":', '25}'])
    assert edit.propose({"x": 2}, "move right", "test", "test", {"board_name": "test"}) == {"x": 25}


def test_fish_preview_is_in_memory_and_never_truncates(monkeypatch):
    from distr.core.agent.services.tts import fishaudio_client
    data = io.BytesIO()
    with wave.open(data, "wb") as f:
        f.setparams((1, 2, 16000, 0, "NONE", ""))
        f.writeframes(bytes(32000))
    monkeypatch.setattr(edit, "load_settings_from_db", lambda: {"fishaudio_key": "test"})
    monkeypatch.setattr(fishaudio_client, "synthesize_audio", lambda *args, **kw: data.getvalue())
    assert edit.voice_preview("One line", 1.2) == data.getvalue()
    with pytest.raises(ValueError, match="Shorten"):
        edit.voice_preview("One line", .5)


def test_preview_has_isolated_integer_turn_scope(monkeypatch):
    scopes = []

    def stream(*args, **kwargs):
        scopes.append(int(kwargs["chat_id"]))
        return ['{"title":"New"}']

    monkeypatch.setattr(edit, "load_settings_from_db", lambda: {})
    monkeypatch.setattr(edit.runtime, "create_stream", stream)
    for _ in range(2):
        edit.propose({"title": "Old"}, "Rename", "ollama", "test", {"board_name": "test"})
    assert len(set(scopes)) == 2 and max(scopes) < 0


STORYBOARD_WIRE = (
    '# decisions-board-layers: [{"kind":"hyperframe","id":"guide01","lane":"Guide","name":"Install","slug":"guide-01","x":5.6,"y":27.1,"w":37.5,"h":50,"start":0,"duration":28.8,"steps":[[0,"Decisions AI","A desktop workspace."],[3.92,"Download","Visit site."]]}]\n'
    '# decisions-board-order: 1\n'
    '# decisions-board-duration: 28.8\n'
    'screen "Install (0.00s-28.80s)" id=shot_01 route="/shot/01" layout=v2 vw=1280 ph=720 bg=dark\n'
    '  section w=fill pad="24"\n'
    '    heading "Install" fs=24 tone=light\n'
)


def test_decode_accepts_patch_cutroom_layers_and_rejects_stale_revision():
    from distr.core.planning import conversation as conv

    raw = '{"reply":"Updated step","edits":[{"id":273,"expected_revision":4,"tool":"patch_cutroom_layers","layer_patches":[{"op":"update_step","layer_id":"guide01","step_index":1,"title":"Get started"}]}]}'
    decoded = conv._decode(raw, {273: 4})
    assert decoded["edits"][0]["tool"] == "patch_cutroom_layers"

    with pytest.raises(ValueError, match="revision"):
        conv._decode(raw, {273: 5})
    with pytest.raises(ValueError, match="layer_patches"):
        conv._decode('{"reply":"Bad","edits":[{"id":273,"expected_revision":4,"tool":"patch_cutroom_layers","layer_patches":[]}]}', {273: 4})


def test_expand_cutroom_patches_updates_steps_and_layers_without_touching_wire():
    import json
    from distr.core.planning.chat_tools import expand_cutroom_patches, normalise_tools

    items = {273: {"id": 273, "item_type": "wireframe", "title": "01 Install", "content_format": "wire", "content": STORYBOARD_WIRE}}
    edits = [{
        "id": 273,
        "expected_revision": 2,
        "tool": "patch_cutroom_layers",
        "layer_patches": [
            {"op": "update_step", "layer_id": "guide01", "step_index": 1, "title": "Get app", "body": "Download the installer."},
            {"op": "add_step", "layer_id": "guide01", "time": 7.04, "title": "Copy command", "body": "Run in Terminal."},
            {"op": "update_layer", "layer_id": "guide01", "fields": {"x": 8, "w": 40}},
            {"op": "add_layer", "layer": {"id": "badge1", "kind": "text", "text": "New", "start": 1, "duration": 2, "x": 10, "y": 10, "w": 20, "h": 12}},
        ],
    }]
    expanded = expand_cutroom_patches(edits, items)
    assert normalise_tools(expanded) == ["update_interface"]
    lines = expanded[0]["content"].splitlines()
    assert lines[0].startswith("# decisions-board-layers: ")
    layers = json.loads(lines[0][len("# decisions-board-layers: "):])
    assert layers[0]["steps"][1] == [3.92, "Get app", "Download the installer."]
    assert layers[0]["steps"][2] == [7.04, "Copy command", "Run in Terminal."]
    assert layers[0]["x"] == 8 and layers[0]["w"] == 40
    assert layers[1]["id"] == "badge1"
    # Shot lines and headers remain byte-for-byte intact
    assert "\n".join(lines[1:]) == "\n".join(STORYBOARD_WIRE.splitlines()[1:])

    # Rejects out-of-frame geometry and removing the last step
    with pytest.raises(ValueError, match="extend outside the frame"):
        expand_cutroom_patches([{"id": 273, "tool": "patch_cutroom_layers", "layer_patches": [
            {"op": "update_layer", "layer_id": "guide01", "fields": {"x": 80, "w": 30}},
        ]}], items)
    with pytest.raises(ValueError, match="too long|1 to 30" if False else "1 to 30"):
        expand_cutroom_patches([{"id": 273, "tool": "patch_cutroom_layers", "layer_patches": [
            {"op": "update_step", "layer_id": "guide01", "step_index": 0, "title": "X" * 35},
        ]}], items)


def test_cutroom_patch_apply_and_undo_round_trip(plan_workspace_db):
    import json
    from distr.core.planning import chat_tools, service

    plan = service.ensure_workspace(board_key="decisions:64", board_provider="decisions",
                                    board_name="Cutroom plan", project_id=plan_workspace_db["project_id"])
    created = service.apply_agent_edits(plan["id"], edits=[{
        "item_type": "wireframe", "title": "01 Install", "content": STORYBOARD_WIRE, "content_format": "wire",
    }], expected_revisions={}, instruction="Seed board")[0]
    untouched = service.apply_agent_edits(plan["id"], edits=[{
        "item_type": "wireframe", "title": "02 Keys", "content": STORYBOARD_WIRE, "content_format": "wire",
    }], expected_revisions={created["id"]: created["revision_count"]}, instruction="Seed second")[0]

    edits = chat_tools.expand_cutroom_patches([{
        "id": created["id"],
        "expected_revision": created["revision_count"],
        "tool": "patch_cutroom_layers",
        "layer_patches": [{"op": "update_step", "layer_id": "guide01", "step_index": 0, "title": "Start here"}],
    }], {created["id"]: created})
    chat_tools.normalise_tools(edits)
    applied = service.apply_agent_edits(plan["id"], edits=edits,
                                        expected_revisions={created["id"]: created["revision_count"], untouched["id"]: untouched["revision_count"]},
                                        instruction="Rename step 1", source="ai")[0]
    layers_after = json.loads(applied["content"].splitlines()[0][len("# decisions-board-layers: "):])
    assert layers_after[0]["steps"][0][1] == "Start here"
    items_after = {i["id"]: i for i in service.get_workspace(plan["id"])["items"]}
    assert items_after[untouched["id"]]["content"] == untouched["content"]

    restored = chat_tools.restore_revision(plan["id"], created["id"], revision=1, expected_revision=applied["revision_count"])
    layers_undone = json.loads(restored["content"].splitlines()[0][len("# decisions-board-layers: "):])
    assert layers_undone[0]["steps"][0][1] == "Decisions AI"


def test_chat_turn_orchestrates_patch_cutroom_layers_and_emits_tool_card(store, monkeypatch):
    import json
    from distr.core.db.workflow import PlanItem
    from distr.core.planning import chat_tools, service

    respond(monkeypatch, {"reply": "Created board", "edits": [{
        "tool": "create_interface", "item_type": "wireframe", "title": "01 Install",
        "content": STORYBOARD_WIRE, "content_format": "wire",
    }]})
    create_card = send()["messages"][-1]["tool_calls"][0]
    board_id = create_card["id"]

    calls = respond(monkeypatch, {"reply": "Updated step 2 heading.", "edits": [{
        "id": board_id,
        "expected_revision": create_card["to_revision"],
        "tool": "patch_cutroom_layers",
        "layer_patches": [{"op": "update_step", "layer_id": "guide01", "step_index": 1, "title": "Get started"}],
    }]})
    result = send()
    system_prompt = calls[0][2][0]["content"]
    assert "patch_cutroom_layers" in system_prompt
    card = result["messages"][-1]["tool_calls"][0]
    assert card["tool"] == "update_interface" and card["status"] == "applied"
    assert card["from_revision"] == 1 and card["to_revision"] == 2

    with store[0]() as db:
        updated = db.get(PlanItem, board_id)
        layers = json.loads(updated.content.splitlines()[0][len("# decisions-board-layers: "):])
    assert layers[0]["steps"][1][1] == "Get started"

    restored = chat_tools.restore_revision(1, board_id, revision=1, expected_revision=2)
    undone_layers = json.loads(restored["content"].splitlines()[0][len("# decisions-board-layers: "):])
    assert undone_layers[0]["steps"][1][1] == "Download"


def test_patch_cutroom_layers_updates_card_icon_title_and_animation(plan_workspace_db):
    import json
    from distr.core.planning import chat_tools, service

    plan = service.ensure_workspace(
        board_key="decisions:164",
        board_provider="decisions",
        board_name="Cutroom card plan",
        project_id=plan_workspace_db["project_id"],
    )
    card = {
        "kind": "card",
        "id": "el_card_1",
        "lane": "Card 1",
        "name": "Scattered Terminals",
        "title": "Scattered Terminals",
        "subtitle": "",
        "icon": "terminal",
        "accent_color": "#f87171",
        "card_style": "tile",
        "rotation": -1.5,
        "x": 18,
        "y": 56,
        "width_pct": 19.2,
        "start": 6.0,
        "duration": 7.0,
        "animation": "slide-left",
        "exit_animation": "fade",
        "anim_in_s": 0.5,
    }
    initial = (
        "# decisions-board-layers: " + json.dumps([card]) + "\n"
        "# decisions-board-order: 1\n"
        "# decisions-board-duration: 13.0\n"
        'screen "Stop Tab Chaos (0.00s-13.00s)" id=plate_framed route="/shot/01" layout=v2 vw=1280 ph=800 bg=dark\n'
        '  section w=fill pad="24"\n'
        '    heading "Stop Tab Chaos" fs=24 tone=light\n'
    )
    created = service.apply_agent_edits(
        plan["id"],
        edits=[{
            "item_type": "wireframe",
            "title": "01 Card Scene",
            "content": initial,
            "content_format": "wire",
        }],
        expected_revisions={},
        instruction="Seed card board",
    )[0]
    edits = chat_tools.expand_cutroom_patches([{
        "id": created["id"],
        "expected_revision": created["revision_count"],
        "tool": "patch_cutroom_layers",
        "layer_patches": [{
            "op": "update_layer",
            "layer_id": "el_card_1",
            "fields": {
                "title": "Clean Workspaces",
                "icon": "folder",
                "accent_color": "#38bdf8",
                "animation": "pop",
                "rotation": 0.0,
            },
        }],
    }], {created["id"]: created})
    chat_tools.normalise_tools(edits)
    applied = service.apply_agent_edits(
        plan["id"],
        edits=edits,
        expected_revisions={created["id"]: created["revision_count"]},
        instruction="Update card 1",
        source="ai",
    )[0]
    layers = json.loads(applied["content"].splitlines()[0][len("# decisions-board-layers: "):])
    assert layers[0]["kind"] == "card"
    assert layers[0]["title"] == "Clean Workspaces"
    assert layers[0]["icon"] == "folder"
    assert layers[0]["accent_color"] == "#38bdf8"
    assert layers[0]["animation"] == "pop"
    assert layers[0]["rotation"] == 0.0

    restored = chat_tools.restore_revision(
        plan["id"], created["id"], revision=1, expected_revision=applied["revision_count"]
    )
    undone_layers = json.loads(restored["content"].splitlines()[0][len("# decisions-board-layers: "):])
    assert undone_layers[0]["title"] == "Scattered Terminals"
    assert undone_layers[0]["icon"] == "terminal"
