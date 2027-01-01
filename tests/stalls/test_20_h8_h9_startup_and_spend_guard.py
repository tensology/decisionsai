"""H8 & H9: Startup stability (single-instance lock, Telegram STT wait, stale automation
reconciliation) and Spend/Routing Guard (Flash/Neon lock + OpenRouter 402 queue pause).
"""
from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from distr.core.db.workflow import AutoWorkflowRun
from distr.core.workflow.spend_routing_guard import (
    DEFAULT_DEV_FLASH_MODEL,
    DEFAULT_DEV_FLASH_PROVIDER,
    enforce_dev_workflow_model,
    is_local_qwen_model,
    is_openrouter_payment_required,
    pause_run_for_billing_error,
)
from tests.stalls.conftest import seed_workflow_graph


def test_h8_launcher_scripts_have_atomic_single_instance_locks():
    repo_root = Path(__file__).resolve().parents[2]
    dock = (repo_root / "bin" / "dock-app-launcher.sh").read_text(encoding="utf-8")
    runner = (repo_root / "bin" / "decisions-run.sh").read_text(encoding="utf-8")
    assert 'LOCK_DIR="$RUN_DIR/launch.lock"' in dock
    assert 'mkdir "$LOCK_DIR"' in dock
    assert 'existing_run_pid="$(cat "$RUN_DIR/decisions-run.pid"' in runner


def test_h8_telegram_voice_waits_for_stt_queue_on_startup():
    from distr.core.integrations.telegram.messages import TelegramMessagesMixin

    fake_app = SimpleNamespace(agent_command_queue=None, stt_ready=False)

    def _become_ready():
        time.sleep(0.15)
        fake_app.agent_command_queue = object()
        fake_app.stt_ready = True

    t = threading.Thread(target=_become_ready, daemon=True)
    t.start()
    with patch("PySide6.QtWidgets.QApplication.instance", return_value=fake_app):
        app = TelegramMessagesMixin._wait_for_stt_ready_app(timeout_s=2.0, poll_s=0.05)
    t.join(timeout=2.0)
    assert app is fake_app
    assert app.agent_command_queue is not None
    assert app.stt_ready is True


def test_h9_dev_workflow_routing_blocks_local_qwen_and_pauses_on_openrouter_402(isolated_db, temp_git_repo):
    assert is_local_qwen_model("ollama", "qwen4") is True
    assert enforce_dev_workflow_model("ollama", "qwen4") == (DEFAULT_DEV_FLASH_PROVIDER, DEFAULT_DEV_FLASH_MODEL)
    assert enforce_dev_workflow_model("openrouter", "deepseek/deepseek-v4.1-flash-1214") == (
        "openrouter",
        "deepseek/deepseek-v4.1-flash-1214",
    )
    assert enforce_dev_workflow_model("gemini", "gemini-4-neon") == ("gemini", "gemini-4-neon")

    assert is_openrouter_payment_required("HTTP 402 Payment Required: insufficient credits") is True
    assert is_openrouter_payment_required("HTTP 500 Internal Server Error") is False

    sf = isolated_db["session_factory"]
    with sf() as db:
        seeded = seed_workflow_graph(db, project_folder=str(temp_git_repo), step_count=1, ticket_count=1)
        run = AutoWorkflowRun(
            workflow_id=seeded["workflow"].id,
            board_id=seeded["board"].id,
            ticket_id=seeded["tickets"][0].id,
            status="running",
            current_step_id=seeded["steps"][0].id,
            run_data=json.dumps({}),
        )
        db.add(run)
        db.flush()
        res = pause_run_for_billing_error(db, run, "OpenRouter 402 Payment Required")
        db.commit()
        data = json.loads(run.run_data or "{}")

    assert res["paused"] is True
    assert res["waiting_kind"] == "billing_paused"
    assert run.status == "waiting"
    assert data["queue_paused"] is True
    assert "402" in data["waiting_prompt"]
