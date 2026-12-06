"""Playwright E2E tests for hardened Third Party Vendors and Connector user flows."""

import json

import pytest
from playwright.sync_api import Page, Route, expect


pytestmark = pytest.mark.e2e_playwright
BASE_URL = "http://127.0.0.1:8765"


def test_first_time_api_key_validation_shows_inline_error_then_success(page: Page):
    def route_thirdparty_get(route: Route):
        route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"ollama_url": "http://localhost:11434/", "openai_enabled": False, "openai_key_set": False}),
        )

    def route_validate(route: Route):
        body = route.request.post_data_json or {}
        if body.get("key") == "sk-bad":
            route.fulfill(status=200, content_type="application/json", body=json.dumps({"valid": False, "error": "Invalid API key"}))
        else:
            route.fulfill(status=200, content_type="application/json", body=json.dumps({"valid": True, "error": ""}))

    page.route("**/api/thirdparty", route_thirdparty_get)
    page.route("**/api/validate", route_validate)
    page.goto(f"{BASE_URL}/settings#thirdparty", wait_until="domcontentloaded")

    page.get_by_role("button", name="Edit OpenAI", exact=True).click()
    expect(page.get_by_text("Enable the switch above to enter or update this API key.", exact=True)).to_be_visible()

    page.locator("#openai_enabled_switch").click()
    page.locator("#openai_key").fill("sk-bad")
    page.locator("#openai_validate").click()

    expect(page.locator("#openai_validation_status")).to_contain_text("Needs attention")
    expect(page.locator("#openai_validation_status")).to_contain_text("Invalid API key")

    page.locator("#openai_key").fill("sk-good")
    page.locator("#openai_validate").click()
    expect(page.locator("#openai_validation_status")).to_contain_text("Validated")


def test_google_first_time_setup_modal_has_all_apis_and_closes_on_escape(page: Page):
    page.route(
        "**/api/advanced/connection-status",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"google_connected": False, "google_oauth_configured": False, "google_error": ""}),
        ),
    )
    page.route(
        "**/api/advanced/google/oauth-url?*",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({
                "url": None,
                "needs_config": True,
                "javascript_origin": BASE_URL,
                "redirect_uri": f"{BASE_URL}/api/advanced/google/callback",
            }),
        ),
    )
    page.goto(f"{BASE_URL}/settings?subtab=connect&provider=google#thirdparty", wait_until="domcontentloaded")

    expect(page.get_by_text("First-time setup: click Connect to upload your Google OAuth client secret JSON.")).to_be_visible()
    expect(page.get_by_role("button", name="Upload OAuth JSON", exact=True)).to_be_visible()
    page.get_by_role("button", name="Connect", exact=True).click()

    modal = page.locator("#google_setup_modal")
    expect(modal).to_be_visible()
    expect(modal.get_by_role("link", name="Sheets API", exact=True)).to_be_visible()
    expect(modal.get_by_role("link", name="Slides API", exact=True)).to_be_visible()
    page.keyboard.press("Escape")
    expect(modal).to_be_hidden()


def test_telegram_qr_instruction_and_expired_handling(page: Page):
    page.route(
        "**/api/advanced/connection-status",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"telegram_connected": False}),
        ),
    )
    page.route(
        "**/api/advanced/telegram/request",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({
                "token": "tg-tok-1",
                "app_user_id": "session_1",
                "link": "https://telegram.me/DecisionsAIBot?start=tg-tok-1",
                "qr_code": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==",
            }),
        ),
    )
    page.route(
        "**/api/advanced/telegram/status",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"status": "expired"}),
        ),
    )
    page.goto(f"{BASE_URL}/settings?subtab=connect&provider=telegram#thirdparty", wait_until="domcontentloaded")

    expect(page.get_by_text("Link Desktop Device")).to_have_count(0)
    expect(page.locator("#thirdparty_connect_detail").get_by_text("tap Start in the bot chat", exact=False)).to_be_visible()

    page.locator("#thirdparty_telegram_action").click()
    expect(page.locator("#thirdparty_telegram_link")).to_be_visible()
    expect(page.locator("#thirdparty_telegram_status")).to_contain_text("QR code expired", timeout=6_000)


def test_slack_connector_labels_validation_and_save(page: Page):
    page.route(
        "**/api/advanced/connection-status",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"slack_bot_configured": False, "slack_signing_configured": False}),
        ),
    )
    page.route(
        "**/api/advanced/integration-connectors",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"success": True, "slack_bot_token": "", "slack_signing_secret": ""}),
        ),
    )
    page.route(
        "**/api/advanced/validate/connector",
        lambda route: route.fulfill(
            status=200,
            content_type="application/json",
            body=json.dumps({"valid": True, "error": ""}),
        ),
    )
    page.goto(f"{BASE_URL}/settings?subtab=connect&provider=slack#thirdparty", wait_until="domcontentloaded")

    detail = page.locator("#thirdparty_connect_detail")
    expect(detail.get_by_label("Slack bot token (xoxb-...)", exact=True)).to_be_visible()
    expect(detail.get_by_label("Slack signing secret", exact=True)).to_be_visible()
    page.locator("#thirdparty_slack_bot_token").fill("xoxb-test-token")
    page.locator("#thirdparty_connector_validate").click()
    expect(page.locator("#thirdparty_connector_status")).to_contain_text("Credentials validated")
