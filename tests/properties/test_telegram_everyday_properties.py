"""Property tests for Telegram everyday reflex flows: Google Maps, directions, and local file lookup.

Proves that:
1. Single addresses, natural-language map asks, multi-line pasted addresses, and
   origin-to-destination directions always generate valid, percent-encoded Google Maps,
   Apple Maps, Waze, and Uber URLs.
2. Normal chat messages, URLs, slash commands, and code snippets are never falsely hijacked.
3. ``find_local_file`` locates files in top-level folders AND 1-level subfolders (e.g. Downloads/AI/)
   while strictly rejecting path traversal inputs.
"""
from __future__ import annotations

from urllib.parse import urlparse

from hypothesis import given, settings as hyp_settings
from hypothesis import strategies as st

from distr.core.integrations.telegram.telegram_reflex import (
    build_maps_links,
    detect_address_query,
    detect_directions_query,
    find_local_file,
    try_handle_reflex,
)


_PLACE_STRATEGY = st.sampled_from(
    [
        "Plumstead, Cape Town",
        "12 Main Road, Rondebosch",
        "42 Kloof Street, Gardens, Cape Town",
        "V&A Waterfront",
        "Stellenbosch Central",
        "OR Tambo International Airport",
        "Sea Point Promenade, 8005",
    ]
)


@hyp_settings(max_examples=40, deadline=None)
@given(
    prefix=st.sampled_from(
        [
            "maps",
            "google maps",
            "directions to",
            "navigate to",
            "route to",
            "where is",
            "pin",
            "get me a google maps link for",
            "can you send me a google map link to",
            "how do i get to",
            "map link:",
        ]
    ),
    place=_PLACE_STRATEGY,
)
def test_natural_language_maps_requests_produce_valid_links(prefix, place):
    text = f"{prefix} {place}"
    detected = detect_address_query(text)
    assert detected is not None
    assert place.split(",")[0].lower() in detected.lower()

    res = try_handle_reflex(text)
    assert res.handled is True
    assert res.kind == "address_maps"
    links = res.metadata["links"]
    for key in ("google_maps", "waze", "apple_maps", "uber"):
        url = links[key]
        parsed = urlparse(url)
        assert parsed.scheme == "https"
        assert parsed.netloc
        assert " " not in url
        assert "\n" not in url


@hyp_settings(max_examples=40, deadline=None)
@given(
    lead=st.sampled_from(
        [
            "directions",
            "route",
            "navigate",
            "how do i get",
            "google maps directions",
            "get me a google maps link for directions",
            "can you send me directions",
        ]
    ),
    origin=_PLACE_STRATEGY,
    dest=_PLACE_STRATEGY,
)
def test_origin_to_destination_directions_produce_dir_urls(lead, origin, dest):
    text = f"{lead} from {origin} to {dest}"
    route = detect_directions_query(text)
    assert route is not None
    assert route[0] == origin
    assert route[1] == dest

    links = build_maps_links(dest, origin=origin)
    assert links["google_maps"].startswith("https://www.google.com/maps/dir/?api=1&origin=")
    assert "&destination=" in links["google_maps"]
    assert links["apple_maps"].startswith("https://maps.apple.com/?saddr=")

    res = try_handle_reflex(text)
    assert res.handled is True
    assert res.kind == "address_maps"
    assert res.metadata["origin"] == origin
    assert res.metadata["address"] == dest
    assert res.reply_markup is not None


@hyp_settings(max_examples=30, deadline=None)
@given(
    num=st.integers(min_value=1, max_value=9999),
    street=st.sampled_from(["Main Road", "Kloof Street", "Beach Boulevard", "Oak Avenue", "Park Close"]),
    suburb=st.sampled_from(["Plumstead", "Gardens", "Sea Point", "Newlands"]),
    city=st.sampled_from(["Cape Town 7800", "Cape Town, 8001", "Johannesburg 2196"]),
)
def test_multiline_pasted_street_address_detected(num, street, suburb, city):
    pasted = f"{num} {street}\n{suburb}\n{city}"
    detected = detect_address_query(pasted)
    assert detected is not None
    assert "\n" not in detected
    assert str(num) in detected


@hyp_settings(max_examples=40, deadline=None)
@given(
    msg=st.sampled_from(
        [
            "Hey Hayley, can you extract the routine from that screenshot?",
            "https://www.google.com/maps/search/?api=1&query=Cape+Town",
            "/status",
            "def foo(): return {1: 2};",
            "What do you think of the gym roof image I just sent?",
            "Please create a markdown file in my downloads folder.",
            "Thanks!",
        ]
    )
)
def test_normal_messages_not_hijacked_by_maps_reflex(msg):
    assert detect_directions_query(msg) is None
    assert detect_address_query(msg) is None


@hyp_settings(max_examples=30, deadline=None)
@given(
    bad_query=st.sampled_from(
        [
            "../etc/passwd",
            "../../.ssh/id_rsa",
            "/etc/hosts",
            "subdir/secret.txt",
            "foo\\bar.txt",
            "",
            "   ",
        ]
    )
)
def test_find_local_file_blocks_traversal_and_finds_subfolder_files(tmp_path_factory, bad_query):
    root = tmp_path_factory.mktemp("downloads")
    sub = root / "AI"
    sub.mkdir()
    target = sub / "2026-12-29 09.30.33.jpg"
    target.write_bytes(b"fakejpg")

    assert find_local_file(bad_query, search_dirs=[root]) == []
    hits = find_local_file("2026-12-29 09.30.33.jpg", search_dirs=[root])
    assert hits == [target]
