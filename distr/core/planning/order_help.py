"""Requirements and verification boundary for the local, read-only Order Help pilot."""
from .measured_scene import render

ROUTE = "/shop/orders/:id/help"
PARENT = "/shop/orders"
FIELDS = ["reference", "payment_status", "created_at"]
STATES = ("populated", "empty", "loading", "failure", "missing", "denied")
FILES = ["frontend/src/pages/shop/order_help.jsx", "frontend/src/pages/shop/orders_list.jsx",
         "frontend/src/pages/routes.jsx", "frontend/src/utils/pageTitles.js"]


def freeze_help(saved, extra, requirements):
    from .build_handoff import freeze_build_intent

    doc = saved["scene"]["document"]
    if (doc.get("screen_id"), doc.get("route"), doc.get("parent"), doc.get("renderer")) != (
            "order-help", ROUTE, "orders", "measured-v1"):
        raise ValueError("Wrong Order help page or parent.")
    assets, seen = set(), set()
    for page in doc["pages"]:
        state, width = page["state"], page["viewport"]
        guest = state == "denied"
        key = (state, width)
        if (key in seen or len(page["frames"]) != 1 or page["frames"][0]["width"] != width
                or page["role"] != ("guest" if guest else "customer")
                or page["destination"] != ("/login" if guest else ROUTE)):
            raise ValueError("Invalid or duplicate Order help view.")
        seen.add(key)
        frame = page["frames"][0]
        render(frame)
        layers = frame["children"]
        assets.update(n["asset"] for n in layers if n.get("asset"))
        if not guest:
            back = [n for n in layers if n.get("id") == "help-back"]
            if len(back) != 1 or back[0].get("action") != PARENT:
                raise ValueError("Conflicting Back to orders link.")
        bindings = [n["binding"] for n in layers if n.get("binding")]
        if sorted(bindings) != sorted(["order.selected."+k for k in FIELDS] if state == "populated" else []):
            raise ValueError("Invalid summary fields or disclosure outside a selected order.")
    if seen != {(state, w) for state in STATES for w in (390, 1280)}:
        raise ValueError("Incomplete Order help design.")
    return freeze_build_intent(
        screen_id="order-help", route=ROUTE, label="Order help", scene_revision=saved["revision"],
        scene_digest=saved["digest"], scene_path=saved["scene_path"], layer_ids=saved["layer_ids"],
        roles=["customer", "guest redirected to login"], responsive_layouts=[1280, 390],
        entry_links=[dict(source_route=PARENT, route=ROUTE, target_id="order-help", label="Order help")],
        exit_links=[dict(route=PARENT, target_id="orders", label="Back to orders")],
        components=["Signed-in Orders shell", "Order summary", "Read-only guidance"],
        assets=sorted(assets), events=[dict(action="Open help for selected reference"),dict(action="Back to orders")],
        bindings=["order.selected."+k for k in FIELDS],
        validation=["Require an exact reference match in the signed-in customer's orders."],
        requirements=[*requirements,
            "Create an authenticated account route. Add Order help per result on desktop and phone.",
            "Read only /api/orders-list/ with the reference as search. Handle pagination, ignore partial matches. "
            "Never call order detail or payment endpoints from Help. Never trust passed order data.",
            "Match the saved layers, copy and spacing. Use the My Orders shell, heading and navigation. "
            "The populated design shows synthetic data. Bind real values dynamically. "
            "Use the empty view for an exact record with no useful status or date. "
            "Missing, 403 and nonmatching orders reveal nothing. Support retry on failure.",
            "Guidance only. No submissions or contact action. Preserve search on Back to orders."],
        allowed_files=FILES, acceptance_checks=["Search, details, browser Back, PDF and help work on both widths.",
            "Use the full saved design, including the final guidance line, all states and the guest redirect."],
        must_stay_unchanged=["Global navigation and product search", "Other pages", "Backend", "Production"],
        extra=extra)
