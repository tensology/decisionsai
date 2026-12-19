from distr.core.planning.beat_content import infer_content_type, logo_spin_ok, normalize_content_type, previs_mismatch


def test_content_type_follows_the_beat_text():
    assert infer_content_type("chapter screenshot of the settings page") == "presentation"
    assert infer_content_type("llama jumps through the oracle on a wet stage") == "intro_3d"
    assert infer_content_type("logo lockup, then the camera finds the llama") == "hybrid"
    assert normalize_content_type("3d", "logo") == "intro_3d"
    assert normalize_content_type("", "wordmark") == "presentation"


def test_logo_spin_is_only_a_presentation_treatment():
    assert logo_spin_ok("presentation")
    assert not logo_spin_ok("intro_3d")
    assert not logo_spin_ok("hybrid")
    assert previs_mismatch("intro_3d", spins=True)
    assert previs_mismatch("presentation", spins=True) is None
    assert previs_mismatch("intro_3d", spins=False) is None
