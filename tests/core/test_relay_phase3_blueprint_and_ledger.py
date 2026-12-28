"""Phase 3 tests: Planning-to-Kanban Blueprint Compiler, RelayCostLedger, and scorecard endpoint."""

from __future__ import annotations

from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient

from distr.core.planning.blueprint_compiler import compile_blueprint_to_ticket_dag
from distr.core.trust.earned_autonomy import EarnedAutonomyStore
from distr.core.trust.relay_ledger import RelayCostLedger, estimate_relay_cost
from distr.core.workflow.board_scheduler import plan_board_waves
from distr.gui.web.routes.development.threads import register_routes


def test_compile_blueprint_to_ticket_dag_and_wave_scheduling(tmp_path):
    autonomy_db = str(tmp_path / "autonomy.db")
    sections = {
        "source": "plan_sections",
        "sections": {
            "interfaces": {
                "label": "Interfaces",
                "items": [
                    {
                        "id": 101,
                        "type": "wireframe",
                        "title": "Billing Settings Screen",
                        "content": "Updates `static/js/billing.js` and `templates/billing.html`.\n- [ ] Shows active plan\n- [ ] Handles upgrade click",
                    },
                    {
                        "id": 102,
                        "type": "wireframe",
                        "title": "Usage Analytics Screen",
                        "content": "Updates `static/js/analytics.js`.\n- [ ] Renders 30-day usage chart",
                    },
                ],
            },
            "data": {
                "label": "Data",
                "items": [
                    {
                        "id": 201,
                        "type": "erd",
                        "title": "Invoices Schema",
                        "content": "Defines tables in `distr/core/db/invoices.py`.\n- [ ] Migration runs cleanly",
                    }
                ],
            },
            "documents": {
                "label": "Documents",
                "items": [
                    {
                        "id": 301,
                        "type": "prd",
                        "title": "Billing API Endpoints",
                        "content": "Exposes REST routes in `distr/gui/web/routes/billing.py`.",
                    }
                ],
            },
        },
    }

    tickets = compile_blueprint_to_ticket_dag(
        sections,
        project_key="acme",
        autonomy_db_path=autonomy_db,
    )
    assert len(tickets) == 4
    # Topological order: Data (stage 0) -> Documents/API (stage 1) -> Interfaces (stage 2)
    stages = [t["stage"] for t in tickets]
    assert stages == [0, 1, 2, 2]

    data_id = tickets[0]["id"]
    api_id = tickets[1]["id"]
    assert tickets[0]["depends_on"] == []
    assert tickets[1]["depends_on"] == [data_id]
    assert tickets[2]["depends_on"] == [api_id]
    assert tickets[3]["depends_on"] == [api_id]

    # File scopes and checkbox acceptance criteria extracted
    assert "distr/core/db/invoices.py" in tickets[0]["file_scope"]
    assert "Migration runs cleanly" in tickets[0]["acceptance_checks"]
    # Sensitive billing screen flagged as critical
    billing_ui = next(t for t in tickets if "Billing Settings" in t["title"])
    assert billing_ui["is_sensitive"] is True
    assert billing_ui["complexity_kind"] == "critical"
    assert billing_ui["execution_tier"] in {"T2", "T3", "T4"}

    # Seamless handoff to Phase 1 Board Scheduler:
    # Wave 1 = Data, Wave 2 = API, Wave 3 = both disjoint UI screens in parallel!
    waves = plan_board_waves(tickets)
    assert len(waves) == 3
    assert [t["id"] for t in waves[0]] == [data_id]
    assert [t["id"] for t in waves[1]] == [api_id]
    assert len(waves[2]) == 2


def test_compile_blueprint_retains_explicit_cycles_for_scheduler(tmp_path):
    items = [
        {"id": "a", "type": "api", "title": "Service A", "depends_on": ["b"], "file_scope": ["src/a.py"]},
        {"id": "b", "type": "api", "title": "Service B", "depends_on": ["a"], "file_scope": ["src/b.py"]},
    ]
    tickets = compile_blueprint_to_ticket_dag(items, project_key="cyc", autonomy_db_path=str(tmp_path / "a.db"))
    assert len(tickets) == 2
    assert {t["id"]: t["depends_on"] for t in tickets} == {"a": ["b"], "b": ["a"]}
    blocked = {}
    assert plan_board_waves(tickets, blocked=blocked) == []
    assert blocked["a"] == "cycle: a -> b -> a"


def test_relay_cost_ledger_savings_and_scorecard(tmp_path):
    # 5% L1 + 85% L2 + 10% L3 = 100k tokens total
    costs = estimate_relay_cost(
        {"layer1_architect": 5_000, "layer2_swarm": 85_000, "layer3_polish": 10_000}
    )
    assert costs["frontier_baseline_usd"] == 1.0
    assert costs["total_usd"] < 0.20
    assert costs["savings_pct"] > 80.0

    ledger_db = tmp_path / "relay_ledger.db"
    autonomy_db = tmp_path / "autonomy.db"
    with EarnedAutonomyStore(db_path=autonomy_db) as store:
        for _ in range(10):
            store.record_outcome("acme", "general", passed=True)

    with RelayCostLedger(db_path=ledger_db) as ledger:
        # Run 1: Fast-path skip polish, first-pass verified
        ledger.record_run(
            project_key="acme",
            ticket_id="T-1",
            tier="T2",
            status="completed",
            tokens_by_layer={"layer1_architect": 4_000, "layer2_swarm": 80_000, "layer3_polish": 0},
            wall_ms=12_000,
            polish_policy="skip",
            blind_verdict="unbroken",
            verified_first_pass=True,
        )
        # Run 2: Simulated pipeline output with visual polish & 1 repair retry
        fake_pipeline_result = {
            "ok": True,
            "status": "completed",
            "tokens_by_layer": {"layer1_architect": 5_000, "layer2_swarm": 70_000, "layer3_polish": 10_000},
            "polish_decision": {"policy": "visual_polish"},
            "merge": {"blind_verdict": {"verdict": "unbroken"}},
            "layer2": {"results": [{"worker_id": "w1", "repair_attempts": 1}]},
        }
        ledger.record_pipeline_result(
            fake_pipeline_result,
            project_key="acme",
            ticket_id="T-2",
            tier="T3",
            wall_ms=24_000,
        )
        # Run 3: Blind verifier caught a defect
        ledger.record_run(
            project_key="acme",
            ticket_id="T-3",
            tier="T3",
            status="failed",
            tokens_by_layer={"layer1_architect": 3_000, "layer2_swarm": 40_000, "layer3_polish": 0},
            wall_ms=9_000,
            polish_policy="security_polish",
            blind_verdict="broken",
            verified_first_pass=False,
        )

        card = ledger.project_scorecard("acme", autonomy_db_path=str(autonomy_db))
        assert card["total_tickets"] == 3
        assert card["verified_tickets"] == 2
        assert card["verified_first_pass_count"] == 1
        assert card["verified_first_pass_rate"] == 33.33
        assert card["polish_skip_rate"] == 33.33
        assert card["blind_verifier_catch_rate"] == 33.33
        assert card["estimated_savings_pct"] > 75.0
        assert card["avg_cost_per_verified_ticket_usd"] > 0.0
        assert card["by_tier"] == {"T2": 1, "T3": 2}
        assert card["calibration"]["calibration_state"] == "relaxed"


def test_relay_scorecard_http_endpoint(tmp_path, monkeypatch):
    ledger_db = tmp_path / "relay_http.db"
    monkeypatch.setenv("DECISIONS_RELAY_LEDGER_DB", str(ledger_db))
    monkeypatch.setenv("DECISIONS_TRUST_SCORE_DB", str(tmp_path / "trust_http.db"))

    with RelayCostLedger(db_path=ledger_db) as ledger:
        ledger.record_run(
            project_key="demo-proj",
            ticket_id="TK-9",
            tier="T2",
            status="completed",
            tokens_by_layer={"layer1_architect": 5_000, "layer2_swarm": 85_000, "layer3_polish": 5_000},
            wall_ms=8_500,
            polish_policy="skip",
            blind_verdict="unbroken",
            verified_first_pass=True,
        )

    app = FastAPI()
    router = APIRouter(prefix="/api")
    register_routes(router, templates=None)
    app.include_router(router)
    client = TestClient(app)

    resp = client.get("/api/development/projects/demo-proj/relay-scorecard")
    assert resp.status_code == 200
    body = resp.json()
    assert body["success"] is True
    assert body["project_key"] == "demo-proj"
    assert body["scorecard"]["total_tickets"] == 1
    assert body["scorecard"]["verified_first_pass_rate"] == 100.0
    assert body["scorecard"]["estimated_savings_pct"] > 80.0
    assert len(body["recent_runs"]) == 1
    assert body["recent_runs"][0]["ticket_id"] == "TK-9"
