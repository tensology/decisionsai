import json
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

from distr.core.skin_discovery import BUILTIN_SKIN_IDS


ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "distr/gui/web"
AVATARS = ROOT / "assets/avatars"


def test_skin_settings_remove_green_fringe_and_allow_zip_import(tmp_path):
    skins = []
    for name in BUILTIN_SKIN_IDS:
        config = json.loads((AVATARS / name / "skin.json").read_text())
        skins.append(
            {
                "name": config["name"],
                "folder_name": name,
                "type": config["type"],
                "idle_animation": config["events"]["idle"]["animation"],
                "visualization": config.get("visualization"),
                "model_3d": config.get("model_3d"),
                **config["rendering"],
            }
        )
    markup = (WEB / "templates/settings/sections/skins.html").read_text()
    imports = []
    requests = []
    saved_configs = []

    def handle(route):
        path = route.request.url.removeprefix("http://skins.test")
        requests.append(path)
        if path == "/":
            return route.fulfill(
                content_type="text/html",
                body='<meta name="viewport" content="width=device-width, initial-scale=1">'
                '<link rel="stylesheet" href="/tailwind.css">'
                '<link rel="stylesheet" href="/settings.css">'
                '<main style="padding:16px;background:#1a1f3a">'
                + markup
                + '</main><script src="/preview.js"></script><script src="/mist.js"></script><script type="module" src="/static/shared/js/character_3d_viewer.js"></script><script src="/skins.js"></script>',
            )
        files = {
            "/preview.js": "static/shared/js/skin_video_preview.js",
            "/mist.js": "static/shared/js/mist_visualizer.js",
            "/skins.js": "static/settings/js/skins.js",
            "/tailwind.css": "static/shared/css/tailwind-prod.css",
            "/settings.css": "static/settings/css/settings.css",
        }
        if path in files:
            return route.fulfill(path=WEB / files[path])
        if path.startswith("/static/"):
            rel = path.lstrip("/")
            return route.fulfill(path=WEB / rel)
        if path == "/api/skins":
            return route.fulfill(json={"skins": skins, "selected_skin": "hayley"})
        if path == "/api/skins/mist/config":
            if route.request.method == "PUT":
                saved_configs.append(json.loads(route.request.post_data))
                return route.fulfill(json={"success": True})
            return route.fulfill(path=AVATARS / "mist/skin.json")
        if path == "/api/skins/mist/size":
            return route.fulfill(json={"skin_name": "mist", "sphere_size": 11, "pixels": 220})
        if path == "/api/skins/mist/prompt-config":
            body = json.loads(route.request.post_data)
            vis = dict(body.get("current_visualization") or {})
            vis["shape"] = "triangle"
            vis["mode"] = "milkdrop"
            return route.fulfill(json={"visualization": vis, "summary": "Applied shape=triangle, mode=milkdrop.", "source": "local"})
        if path == "/api/skins/voice-player/prefs":
            return route.fulfill(json={"proportion": 1.33, "px": 240, "player_px": 240, "locked": True})
        if path == "/api/skins/import":
            imports.append(route.request.post_data_buffer)
            return route.fulfill(json={"name": "Imported Fox"})
        if "/preview/" in path:
            name, _, filename = path.split("/")[-3:]
            return route.fulfill(path=AVATARS / name / filename)
        return route.fulfill(json={})

    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 960, "height": 700})
        page.route("http://skins.test/**", handle)
        page.goto("http://skins.test/")

        for skin in skins:
            card = page.locator(f'[data-folder="{skin["folder_name"]}"]')
            if skin["folder_name"] not in {"hayley", "headphone-llama"}:
                if skin["idle_animation"].endswith(".webp"):
                    image = card.locator("img")
                    expect(image).to_be_visible()
                    expect(image).to_have_js_property("naturalWidth", 640)
                continue
            canvas = card.locator("canvas")
            expect(canvas).to_be_visible()
            canvas.evaluate(
                """canvas => new Promise((resolve, reject) => {
                    const start = performance.now();
                    function check() {
                        const {width, height} = canvas;
                        const rgba = canvas.getContext('2d').getImageData(0, 0, width, height).data;
                        let opaque = 0;
                        let green = 0;
                        for (let i = 0; i < rgba.length; i += 4) {
                            if (rgba[i + 3] === 255) opaque++;
                            if (rgba[i + 3] > 32 &&
                                rgba[i + 1] - Math.max(rgba[i], rgba[i + 2]) > 35) green++;
                        }
                        if (opaque > 0) {
                            if (rgba[3] !== 0 || opaque < width * height / 5 || green > 50) {
                                reject(new Error(`Bad matte: opaque=${opaque}, green=${green}`));
                            } else resolve();
                        } else if (performance.now() - start > 3000) {
                            reject(new Error('Avatar did not render'));
                        } else requestAnimationFrame(check);
                    }
                    check();
                })"""
            )

        expect(page.locator("[data-skin-card]")).to_have_count(len(BUILTIN_SKIN_IDS))
        # Mist must be slot #2 and 3D Character slot #3
        expect(page.locator("[data-skin-card]").nth(1)).to_have_attribute("data-folder", "mist")
        expect(page.locator("[data-skin-card]").nth(2)).to_have_attribute("data-folder", "3d-character")
        expect(page.locator('[data-folder="3d-character"] canvas[data-character3d="true"]')).to_be_visible()
        mist_card_canvas = page.locator('[data-folder="mist"] canvas[data-mist-visualizer]')
        expect(mist_card_canvas).to_be_visible()
        frame_a = mist_card_canvas.evaluate("c => c.toDataURL()")
        page.wait_for_timeout(250)
        frame_b = mist_card_canvas.evaluate("c => c.toDataURL()")
        assert frame_a != frame_b, "Mist grid card canvas did not animate across frames"

        # Verify 6 cards per row at desktop widths (1280, 1440) and no label overflow across widths
        for width in (1440, 1280, 960, 768, 390):
            page.set_viewport_size({"width": width, "height": 700})
            if width >= 1280:
                tops = page.locator("[data-skin-card]").evaluate_all(
                    "cards => cards.slice(0, 6).map(c => Math.round(c.getBoundingClientRect().top))"
                )
                assert len(set(tops)) == 1, f"Expected 6 cards on first row at {width}px, got tops={tops}"
            assert page.locator("[data-skin-card] button[aria-label^='Load']").evaluate_all(
                """buttons => buttons.every(button => {
                    const label = button.previousElementSibling;
                    return label.getBoundingClientRect().right <= button.getBoundingClientRect().left + 1;
                })"""
            )
            page.locator("#skins_grid").screenshot(path=tmp_path / f"grid-{width}.png")

        # Open Mist editor and verify prompt bar, Test TTS, Controls, and JSON tabs
        page.set_viewport_size({"width": 1280, "height": 800})
        page.locator('[data-folder="mist"] button[aria-label="Edit Mist"]').click()
        expect(page.locator("#visualizer_detail")).to_be_visible()
        expect(page.locator("#vis_preview_stage canvas[data-mist-visualizer]")).to_be_visible()
        page.locator("#vis_test_tts_btn").click()
        expect(page.locator("#vis_test_tts_btn")).to_have_attribute("aria-pressed", "true")
        page.locator("#vis_prompt_input").fill("triangle milkdrop")
        page.locator("#vis_prompt_apply").click()
        expect(page.locator("#vis_shape")).to_have_value("triangle")
        expect(page.locator("#vis_mode")).to_have_value("milkdrop")
        page.locator("#vis_tab_btn_json").click()
        expect(page.locator("#vis_json_editor")).to_be_visible()
        assert '"shape": "triangle"' in page.locator("#vis_json_editor").input_value()
        page.locator("#skins_section_back").click()
        expect(page.locator("#skins_grid")).to_be_visible()

        button = page.get_by_role("button", name="Import Skin ZIP")
        button.focus()
        with page.expect_file_chooser() as chooser:
            button.press("Enter")
        chooser.value.set_files({"name": "fox.zip", "mimeType": "application/zip", "buffer": b"zip"})
        expect(page.get_by_role("status")).to_contain_text("Imported Fox imported and loaded.")
        assert imports == [b"zip"]
        assert not any("masko" in path or "/generate" in path for path in requests)
