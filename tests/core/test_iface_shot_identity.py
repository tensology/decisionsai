"""Regression tests for capture identity validation, quarantine, and derived thumbnail invalidation."""
from __future__ import annotations

import json
from pathlib import Path

from distr.core.planning.iface_shots import (
    _shot_records,
    evaluate_shot_identity,
    interface_thumbnails,
    invalidate_quarantined_thumbnails,
    shot_payload,
)


def _write_shot(planning: Path, screen_id: str, meta: dict) -> None:
    (planning / f"{screen_id}.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 16)
    (planning / f"{screen_id}.json").write_text(json.dumps(meta), encoding="utf-8")


def test_home_login_orders_and_admin_identity_checks():
    home = evaluate_shot_identity(
        "home",
        {
            "url": "https://www.merrypak.co.za/",
            "captured_at": "2026-12-06T10:00:00+00:00",
            "controls": {"buttons": [{"text": "Search"}, {"text": "Boxes"}]},
        },
    )
    assert home["valid"] is True
    assert home["quarantined"] is False

    login = evaluate_shot_identity(
        "login",
        {
            "url": "https://www.merrypak.co.za/login",
            "captured_at": "2026-12-06T09:23:00+00:00",
            "controls": {"buttons": [{"text": "toggle password visibility"}, {"text": "Login"}]},
        },
    )
    assert login["valid"] is True
    assert login["quarantined"] is False

    orders_guest_redirect = evaluate_shot_identity(
        "orders",
        {
            "url": "https://www.merrypak.co.za/shop/orders",
            "captured_at": "2026-12-06T09:39:00+00:00",
            "controls": {"buttons": [{"text": "toggle password visibility"}, {"text": "Login"}]},
        },
    )
    assert orders_guest_redirect["valid"] is False
    assert orders_guest_redirect["quarantined"] is True
    assert orders_guest_redirect["quarantine_reason"] == "guest_login_redirect"

    orders_url_redirect = evaluate_shot_identity(
        "orders",
        {
            "url": "https://www.merrypak.co.za/shop/orders",
            "health": {"status_code": 200, "concrete_url": "https://www.merrypak.co.za/login?next=/shop/orders"},
        },
    )
    assert orders_url_redirect["quarantined"] is True
    assert orders_url_redirect["quarantine_reason"] == "redirected_to_login"

    admin_redirect = evaluate_shot_identity(
        "admin-customer",
        {
            "url": "https://www.merrypak.co.za/admin/shop/customer/",
            "controls": {"buttons": [{"text": "Log in arrow_forward"}]},
        },
    )
    assert admin_redirect["quarantined"] is True
    assert admin_redirect["quarantine_reason"] == "admin_login_redirect"


def test_quarantine_blocks_derived_thumbnails_but_preserves_manual_scenes(tmp_path: Path):
    planning = tmp_path / "planning"
    planning.mkdir()
    scenes = planning / "scenes"
    scenes.mkdir()

    # Valid Home capture
    _write_shot(
        planning,
        "home",
        {
            "url": "https://www.merrypak.co.za/",
            "captured_at": "2026-12-06T10:00:00+00:00",
            "controls": {"buttons": [{"text": "Search"}]},
        },
    )
    # Quarantined Orders capture (login form) + stale derived thumbnail
    _write_shot(
        planning,
        "orders",
        {
            "url": "https://www.merrypak.co.za/shop/orders",
            "captured_at": "2026-12-06T09:39:00+00:00",
            "controls": {"buttons": [{"text": "toggle password visibility"}, {"text": "Login"}]},
        },
    )
    (planning / "orders.pencil-thumb.svg").write_text("<svg>stale login</svg>", encoding="utf-8")
    (planning / "orders.pencil-thumb.json").write_text('{"key":"old"}', encoding="utf-8")

    # Quarantined Profile capture WITH a manual .pen scene (manual edit must survive)
    _write_shot(
        planning,
        "profile",
        {
            "url": "https://www.merrypak.co.za/account/profile",
            "captured_at": "2026-12-06T09:40:00+00:00",
            "controls": {"buttons": [{"text": "toggle password visibility"}, {"text": "Login"}]},
        },
    )
    (scenes / "profile.pen").write_text(
        json.dumps({"id": "profile", "width": 1280, "height": 800, "children": []}),
        encoding="utf-8",
    )

    records = _shot_records(str(tmp_path))
    assert records["home"]["current"] is True
    assert records["home"]["quarantined"] is False
    assert records["orders"]["current"] is False
    assert records["orders"]["quarantined"] is True
    assert records["orders"]["health"]["redirected_to_login"] is True

    inv = invalidate_quarantined_thumbnails(str(tmp_path))
    assert "orders" in inv["quarantined"]
    assert "profile" not in inv["quarantined"]
    assert not (planning / "orders.pencil-thumb.svg").exists()
    assert (scenes / "profile.pen").exists()

    thumbs = interface_thumbnails(4, str(tmp_path))
    assert thumbs["orders"]["status"] == "quarantined"
    assert thumbs["orders"]["src"] == ""
    assert thumbs["orders"]["quarantine_reason"] == "guest_login_redirect"


def test_shot_payload_records_identity_and_provenance():
    payload = shot_payload(
        {
            "_health": {
                "status_code": 200,
                "redirected_to_login": True,
                "concrete_url": "http://127.0.0.1:8000/login",
                "role": "guest",
                "state": "default",
                "source": "local",
            }
        },
        url="http://127.0.0.1:8000/shop/orders",
        screen_id="orders",
        wire_hash="abc123",
        stamp="2026-12-31T12:00:00+00:00",
    )
    assert payload["identity"]["quarantined"] is True
    assert payload["identity"]["quarantine_reason"] == "redirected_to_login"
    assert payload["identity"]["role"] == "guest"
    assert payload["identity"]["source"] == "local"
    assert payload["identity"]["revision"] == "abc123"
