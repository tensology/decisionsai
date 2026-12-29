"""Property tests for Telegram everyday reflex flows: Google Maps, directions, and local file lookup.

Proves that:
1. Generated street addresses, natural-language map asks, multi-line pasted addresses, and
   origin-to-destination directions always generate valid, percent-encoded Google Maps,
   Apple Maps, Waze, and Uber URLs.
2. Generated normal chat messages, URLs, slash commands, and code snippets are never falsely hijacked.
3. find_local_file locates files in top-level folders AND 1-level subfolders
   while strictly rejecting generated path traversal inputs.
"""
from __future__ import annotations

from urllib.parse import urlparse

from hypothesis import example, given, settings as hyp_settings
from hypothesis import strategies as st

from distr.core.integrations.telegram.telegram_reflex import (
    build_maps_links,
    detect_address_query,
    detect_directions_query,
    find_local_file,
    try_handle_reflex,
)

_WORD = st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz", min_size=3, max_size=12).filter(
    lambda w: w.lower() not in {"to", "from", "in", "at", "and", "or", "the", "map", "maps", "route", "pin"}
)
_STREET_SUFFIX = st.sampled_from(["Road", "Street", "Avenue", "Boulevard", "Close", "Drive", "Lane"])


@st.composite
def _generated_place(draw):
    kind = draw(st.sampled_from(["street", "suburb_city", "landmark"]))
    if kind == "street":
        num = draw(st.integers(min_value=1, max_value=9999))
        name = draw(_WORD).title()
        suffix = draw(_STREET_SUFFIX)
        suburb = draw(_WORD).title()
        return f"{num} {name} {suffix}, {suburb}"
    if kind == "suburb_city":
        suburb = draw(_WORD).title()
        city = draw(_WORD).title()
        code = draw(st.integers(min_value=1000, max_value=9999))
        return f"{suburb}, {city} {code}"
    w1 = draw(_WORD).title()
    w2 = draw(_WORD).title()
    return f"{w1} {w2}"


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
    place=_generated_place(),
)
@example(prefix="maps", place="Plumstead, Cape Town")
@example(prefix="google maps", place="12 Main Road, Rondebosch")
@example(prefix="where is", place="V&A Waterfront")
@example(prefix="get me a google maps link for", place="Sea Point Promenade, 8005")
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
    origin=_generated_place(),
    dest=_generated_place(),
)
@example(lead="get me a google maps link for directions", origin="Plumstead, Cape Town", dest="Sea Point Promenade, 8005")
@example(lead="directions", origin="12 Main Road, Rondebosch", dest="OR Tambo International Airport")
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
    street_name=_WORD,
    street_suffix=_STREET_SUFFIX,
    suburb=_WORD,
    city=_WORD,
    postal=st.integers(min_value=1000, max_value=9999),
)
@example(num=42, street_name="Kloof", street_suffix="Street", suburb="Gardens", city="Cape Town", postal=8001)
def test_multiline_pasted_street_address_detected(num, street_name, street_suffix, suburb, city, postal):
    pasted = f"{num} {street_name.title()} {street_suffix}\n{suburb.title()}\n{city.title()} {postal}"
    detected = detect_address_query(pasted)
    assert detected is not None
    assert str(num) in detected


_NORMAL_MSG_STRATEGY = st.one_of(
    st.builds(lambda cmd: f"/{cmd}", st.text(alphabet="abcdefghijklmnopqrstuvwxyz_", min_size=2, max_size=12)),
    st.builds(
        lambda host, path: f"https://{host}.example.com/{path}",
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=3, max_size=10),
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=1, max_size=14),
    ),
    st.builds(
        lambda var, val: f"def {var}(): return {val}",
        st.text(alphabet="abcdefghijklmnopqrstuvwxyz", min_size=3, max_size=10),
        st.integers(min_value=0, max_value=999),
    ),
    st.builds(
        lambda w1, w2, w3: f"Please summarize the {w1} {w2} {w3} report",
        _WORD,
        _WORD,
        _WORD,
    ),
)


@hyp_settings(max_examples=40, deadline=None)
@given(msg=_NORMAL_MSG_STRATEGY)
@example(msg="Hey Hayley, can you extract the routine from that screenshot?")
@example(msg="https://example.com/some/path")
@example(msg="/status")
@example(msg="Change the roof to green shade cloth on the courtyard gym photo")
@example(msg="Can you check my unread emails?")
def test_normal_messages_not_hijacked_by_maps_reflex(msg):
    assert detect_address_query(msg) is None
    assert detect_directions_query(msg) is None


_SAFE_SEG = st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789_-", min_size=1, max_size=12)

_TRAVERSAL_STRATEGY = st.one_of(
    st.builds(
        lambda depth, seg: ("../" * depth) + seg,
        st.integers(min_value=1, max_value=5),
        _SAFE_SEG,
    ),
    st.builds(lambda seg: f"/etc/{seg}", _SAFE_SEG),
    st.builds(lambda seg: f"~/{seg}", _SAFE_SEG),
    st.builds(lambda a, b: f"{a}/../../{b}", _SAFE_SEG, _SAFE_SEG),
)


@hyp_settings(max_examples=30, deadline=None)
@given(
    bad_query=_TRAVERSAL_STRATEGY,
    subfolder=_SAFE_SEG,
    stem=_SAFE_SEG,
)
@example(bad_query="../etc/passwd", subfolder="AI", stem="routine_2026")
@example(bad_query="../../.ssh/id_rsa", subfolder="AI", stem="routine_2026")
def test_find_local_file_blocks_traversal_and_finds_subfolder_files(tmp_path_factory, bad_query, subfolder, stem):
    base = tmp_path_factory.mktemp("tg_files")
    downloads = base / "Downloads"
    sub = downloads / subfolder
    sub.mkdir(parents=True)
    target = sub / f"{stem}.md"
    target.write_text("# Routine\n", encoding="utf-8")

    # Traversal must ALWAYS be blocked
    assert find_local_file(bad_query, search_dirs=[downloads]) == []
    # Legitimate 1-level subfolder lookup must succeed
    found = find_local_file(f"{stem}.md", search_dirs=[downloads])
    assert target in found
