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
                **config["rendering"],
            }
        )
    markup = (WEB / "templates/settings/sections/skins.html").read_text()
    imports = []
    requests = []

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
                + '</main><script src="/preview.js"></script><script src="/skins.js"></script>',
            )
        files = {
            "/preview.js": "static/shared/js/skin_video_preview.js",
            "/skins.js": "static/settings/js/skins.js",
            "/tailwind.css": "static/shared/css/tailwind-prod.css",
            "/settings.css": "static/settings/css/settings.css",
        }
        if path in files:
            return route.fulfill(path=WEB / files[path])
        if path == "/api/skins":
            return route.fulfill(json={"skins": skins, "selected_skin": "hayley"})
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
        for width in (960, 768, 390):
            page.set_viewport_size({"width": width, "height": 700})
            assert page.locator("[data-skin-card] button[aria-label^='Load']").evaluate_all(
                """buttons => buttons.every(button => {
                    const label = button.previousElementSibling;
                    return label.scrollWidth <= label.clientWidth + 1
                        && label.getBoundingClientRect().right <= button.getBoundingClientRect().left;
                })"""
            )
            page.locator("#skins_grid").screenshot(path=tmp_path / f"grid-{width}.png")

        button = page.get_by_role("button", name="Import Skin ZIP")
        button.focus()
        with page.expect_file_chooser() as chooser:
            button.press("Enter")
        chooser.value.set_files({"name": "fox.zip", "mimeType": "application/zip", "buffer": b"zip"})
        expect(page.get_by_role("status")).to_contain_text("Imported Fox imported and loaded.")
        assert imports == [b"zip"]
        assert not any("masko" in path or "/generate" in path for path in requests)
