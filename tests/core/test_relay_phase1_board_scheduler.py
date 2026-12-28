"""Relay Engine Phase 1 tests: BoardLeaseScheduler, parallel wave planning, and 3-Altitude packets."""

from __future__ import annotations

from distr.core.workflow.board_scheduler import (
    BoardLeaseScheduler,
    compile_altitude_packet,
    plan_board_waves,
    render_altitude_prompt,
)


def test_board_lease_scheduler_detects_exact_and_directory_overlaps(tmp_path):
    sched = BoardLeaseScheduler(tmp_path, tmp_path / "scheduler.db")
    r1 = sched.acquire_ticket_leases("DecisionsAI", 101, ["distr/core/auth/", "distr/gui/login.js"])
    assert r1["ok"] is True

    # Overlapping file inside leased directory must conflict atomically
    r2 = sched.acquire_ticket_leases("DecisionsAI", 102, ["distr/core/auth/tokens.py", "distr/core/other.py"])
    assert r2["ok"] is False
    assert r2["conflicts"] == {"distr/core/auth/tokens.py": ["101"]}
    # No partial leak of distr/core/other.py
    assert "102" not in sched.active_board_leases("DecisionsAI")

    # Disjoint ticket succeeds concurrently
    r3 = sched.acquire_ticket_leases("DecisionsAI", 103, ["distr/core/billing/invoice.py"])
    assert r3["ok"] is True

    assert sched.release_ticket_leases("DecisionsAI", 101) == 2
    r4 = sched.acquire_ticket_leases("DecisionsAI", 102, ["distr/core/auth/tokens.py", "distr/core/other.py"])
    assert r4["ok"] is True


def test_plan_board_waves_packs_disjoint_tickets_and_chains_overlaps_and_deps():
    tickets = [
        {"id": "T1", "file_scope": ["api/users.py"]},
        {"id": "T2", "file_scope": ["ui/dashboard.js"]},
        {"id": "T3", "file_scope": ["api/users.py", "api/auth.py"]},  # overlaps T1
        {"id": "T4", "file_scope": ["tests/test_ui.py"], "depends_on": ["T2"]},  # depends on T2
    ]
    waves = plan_board_waves(tickets)
    assert len(waves) == 2
    assert [t["id"] for t in waves[0]] == ["T1", "T2"]
    assert [t["id"] for t in waves[1]] == ["T3", "T4"]


def test_compile_and_render_3_altitude_packet_stays_compact_and_includes_siblings(tmp_path):
    sched = BoardLeaseScheduler(tmp_path, tmp_path / "scheduler.db")
    sched.acquire_ticket_leases("Demo", 10, ["distr/api/orders.py"])
    sched.acquire_ticket_leases("Demo", 11, ["distr/ui/checkout.js"])

    packet = compile_altitude_packet(
        project_key="Demo",
        ticket_id=10,
        owned_paths=["./distr/api/orders.py"],
        interface_contract="POST /api/orders -> {order_id: int, total_cents: int}",
        acceptance_checks=["pytest -q tests/test_orders.py"],
        planning_summary="Checkout flow uses Studio dark tokens and instant order receipts.",
        codegraph_hints=["OrderService.create_order called by routes/orders.py"],
        scheduler=sched,
    )

    # Ticket 10 sees sibling 11, not itself
    assert packet["altitude_3_product_board"]["sibling_ticket_leases"] == {"11": ["distr/ui/checkout.js"]}
    assert packet["altitude_1_slice"]["owned_paths"] == ["distr/api/orders.py"]

    prompt = render_altitude_prompt(packet, max_chars=3200)
    assert "[3-ALTITUDE CONTEXT PACKET]" in prompt
    assert "Ticket 11 owns: distr/ui/checkout.js" in prompt
    assert "OrderService.create_order" in prompt
    assert "POST /api/orders" in prompt
    assert len(prompt) <= 3200
