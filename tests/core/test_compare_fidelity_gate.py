"""Section 3 Phase 4: Compare fidelity gate across Home, Orders, and Checkout (3 runs each, 1280 & 390px)."""
from __future__ import annotations

from distr.core.planning.render_score import evaluate_compare_fidelity, summarize_compare_runs


def _page_regions(page: str, width: int) -> list[dict]:
    pad = 16 if width <= 420 else 32
    content_w = width - pad * 2
    if page == "home":
        return [
            {"id": "site-header", "tag": "header", "x": 0, "y": 0, "w": width, "h": 72, "label": "Merrypak"},
            {"id": "global-search", "role": "searchbox", "action": True, "x": pad, "y": 14, "w": min(420, content_w), "h": 44, "label": "Search products"},
            {"id": "hero", "tag": "section", "x": pad, "y": 92, "w": content_w, "h": 260, "label": "Packaging Solutions"},
            {"id": "shop-cta", "role": "link", "action": True, "x": pad, "y": 368, "w": 180, "h": 44, "label": "Shop now"},
            {"id": "featured-grid", "tag": "section", "x": pad, "y": 430, "w": content_w, "h": 300, "label": "Featured"},
            {"id": "site-footer", "tag": "footer", "x": 0, "y": 760, "w": width, "h": 80, "label": "Footer"},
        ]
    if page == "orders":
        return [
            {"id": "site-header", "tag": "header", "x": 0, "y": 0, "w": width, "h": 72, "label": "Merrypak"},
            {"id": "orders-h1", "tag": "h1", "x": pad, "y": 96, "w": min(280, content_w), "h": 36, "label": "My Orders"},
            {"id": "orders-search", "role": "searchbox", "action": True, "x": pad, "y": 144, "w": min(320, content_w), "h": 44, "label": "Search orders"},
            {"id": "orders-table", "tag": "table", "x": pad, "y": 204, "w": content_w, "h": 320, "label": "Orders"},
            {"id": "order-ref-link", "role": "link", "action": True, "x": pad + 8, "y": 248, "w": 140, "h": 28, "label": "MP-10421"},
            {"id": "order-pdf-btn", "role": "button", "action": True, "x": width - pad - 52, "y": 244, "w": 44, "h": 44, "label": "Download PDF"},
            {"id": "orders-pagination", "tag": "nav", "x": pad, "y": 540, "w": content_w, "h": 48, "label": "1-10 of 24"},
            {"id": "site-footer", "tag": "footer", "x": 0, "y": 620, "w": width, "h": 80, "label": "Footer"},
        ]
    # checkout
    return [
        {"id": "site-header", "tag": "header", "x": 0, "y": 0, "w": width, "h": 72, "label": "Merrypak"},
        {"id": "checkout-h1", "tag": "h1", "x": pad, "y": 96, "w": min(280, content_w), "h": 36, "label": "Checkout"},
        {"id": "delivery-form", "tag": "form", "x": pad, "y": 148, "w": content_w, "h": 260, "label": "Delivery details"},
        {"id": "order-summary", "tag": "aside", "x": pad, "y": 424, "w": content_w, "h": 180, "label": "Order summary"},
        {"id": "pay-now-btn", "role": "button", "action": True, "x": pad, "y": 620, "w": 200, "h": 48, "label": "Proceed to payment"},
        {"id": "site-footer", "tag": "footer", "x": 0, "y": 700, "w": width, "h": 80, "label": "Footer"},
    ]


def _jitter(regions: list[dict], dx: float, dy: float) -> list[dict]:
    out = []
    for r in regions:
        copy = dict(r)
        # Keep full-bleed regions within viewport width
        if copy["x"] == 0 and copy["w"] in (1280, 390):
            copy["y"] = copy["y"] + dy
        else:
            copy["x"] = max(0, copy["x"] + dx)
            copy["y"] = copy["y"] + dy
        out.append(copy)
    return out


def test_compare_three_pages_three_runs_each_at_1280_and_390_meets_thresholds_and_records_worst():
    runs = []
    pages = [("home", "guest", "populated"), ("orders", "customer", "populated"), ("checkout", "customer", "populated")]
    for page, role, state in pages:
        for width in (1280, 390):
            original = _page_regions(page, width)
            for attempt in range(3):
                # Proposed vs original and built vs proposed within 1px (IoU >= 0.90 even on 44x44 buttons)
                proposed = _jitter(original, dx=0.5 * attempt, dy=0.5 * attempt)
                built = _jitter(proposed, dx=0.5, dy=0.5)
                res_prop = evaluate_compare_fidelity(
                    original,
                    proposed,
                    width=width,
                    role=role,
                    state=state,
                    scroll_y=0,
                    identity_ok=True,
                    candidate_meta={"width": width, "role": role, "state": state, "scroll_y": 0},
                )
                res_built = evaluate_compare_fidelity(
                    proposed,
                    built,
                    width=width,
                    role=role,
                    state=state,
                    scroll_y=0,
                    identity_ok=True,
                    candidate_meta={"width": width, "role": role, "state": state, "scroll_y": 0},
                )
                assert res_prop["passed"] is True
                assert res_built["passed"] is True
                runs.extend([res_prop, res_built])

    summary = summarize_compare_runs(runs)
    assert summary["total_runs"] == 36  # 3 pages * 2 widths * 3 attempts * 2 pairs
    assert summary["all_passed"] is True
    for width in (1280, 390):
        w_sum = summary["per_width"][width]
        assert w_sum["worst_pass_region_ratio"] >= 0.90
        assert w_sum["worst_median_alignment_error_px"] <= 8.0
        assert w_sum["hard_failures"] == []


def test_compare_hard_fails_always_reject_even_with_high_overlap():
    ref = _page_regions("orders", 1280)

    # 1. Wrong identity
    wrong_id = evaluate_compare_fidelity(ref, ref, width=1280, role="customer", state="populated", identity_ok=False)
    assert wrong_id["passed"] is False
    assert "wrong_identity" in wrong_id["hard_failures"]

    # 2. Missing action (PDF download button dropped)
    no_pdf = [r for r in ref if r["id"] != "order-pdf-btn"]
    missing_act = evaluate_compare_fidelity(ref, no_pdf, width=1280, role="customer", state="populated")
    assert missing_act["passed"] is False
    assert "missing_action:order-pdf-btn" in missing_act["hard_failures"]

    # 3. Misleading label (Orders heading replaced with Login)
    bad_label = [dict(r, label="Login" if r["id"] == "orders-h1" else r["label"]) for r in ref]
    misleading = evaluate_compare_fidelity(ref, bad_label, width=1280, role="customer", state="populated")
    assert misleading["passed"] is False
    assert "misleading_label:orders-h1" in misleading["hard_failures"]

    # 4. Clipping (table overflows viewport width)
    clipped = [dict(r, w=1400 if r["id"] == "orders-table" else r["w"]) for r in ref]
    clip_res = evaluate_compare_fidelity(ref, clipped, width=1280, role="customer", state="populated")
    assert clip_res["passed"] is False
    assert "clipping:orders-table" in clip_res["hard_failures"]

    # 5. Alignment error > 8px fails numeric threshold
    shifted = _jitter(ref, dx=14, dy=14)
    shift_res = evaluate_compare_fidelity(ref, shifted, width=1280, role="customer", state="populated")
    assert shift_res["passed"] is False
    assert shift_res["median_alignment_error_px"] > 8.0
