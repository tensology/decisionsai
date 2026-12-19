from distr.core.planning.blender_3d_layer import _overlay_spec_dict
from distr.core.planning.blender_previz import _infer_camera_move
from distr.core.planning.final_render import _join_video_chain


def test_intro_overlay_does_not_spin_a_logo():
    intro, _ = _overlay_spec_dict({"content_type": "intro_3d", "entity_kind": "logo", "text_3d": "Decisions"}, project_folder=None)
    hero = intro["scene_blueprint"]["entities"][0]
    assert intro["content_type"] == "intro_3d"
    assert intro["transparent"] is False
    assert "rotation_end" not in hero
    assert intro["shots"][0]["object_animations"][0]["object"] == "Hero3D"
    assert intro["shots"][0]["cam_start"] != intro["shots"][0]["cam_end"]

    board, _ = _overlay_spec_dict({"content_type": "presentation", "entity_kind": "logo"}, project_folder=None)
    assert board["scene_blueprint"]["entities"][0]["rotation_end"][2] == 360.0


def test_intro_camera_fallback_is_not_an_orbit():
    assert _infer_camera_move("hold on the stage", 1, "intro_3d") == "track_right"
    assert _infer_camera_move("orbit the logo", 0, "intro_3d") == "orbit_right"


def test_shot_fade_joins_with_a_dissolve():
    faded = _join_video_chain(["[sv0]", "[sv1]"], [4.0, 4.0], [0, 0.5])
    assert "xfade=transition=fade" in faded[0]
    cut = _join_video_chain(["[sv0]", "[sv1]"], [4.0, 4.0], [0, 0])
    assert "concat=n=2" in cut[0]
