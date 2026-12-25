from src.ui import render_button


def test_render_button():
    assert "btn-primary" in render_button("Go")
