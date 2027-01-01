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


def test_h8_single_instance_flock_blocks_second_launch_and_keeps_lock_file(tmp_path):
    """VNX python_singleton (MIT) + Multica keep-lock-file pattern."""
    from distr.core.instance_lock import acquire_single_instance_lock, release_single_instance_lock

    run_dir = tmp_path / "run"
    lock_handle = acquire_single_instance_lock(
        "decisions-app",
        run_dir,
        activate_file="activate.request",
    )
    assert lock_handle is not None
    lock_file = run_dir / "decisions-app.lock"
    assert lock_file.exists()

    # Second launch while first holds the OS flock must be rejected and touch activate.request
    second = acquire_single_instance_lock(
        "decisions-app",
        run_dir,
        activate_file="activate.request",
    )
    assert second is None
    assert (run_dir / "activate.request").exists()

    # Releasing the lock must NOT delete the lock file (prevents inode race on concurrent opens)
    release_single_instance_lock(lock_handle)
    assert lock_file.exists()

    # After release, a new launch can acquire cleanly
    third = acquire_single_instance_lock("decisions-app", run_dir)
    assert third is not None
    release_single_instance_lock(third)


def test_h8_readiness_backoff_caps_attempts_and_never_restarts():
    """Multica daemon-recovery pattern: bounded backoff for readiness probes, no auto-restart."""
    from distr.core.app_restart import wait_for_readiness_with_backoff

    probes = iter([False, False, True])
    delays = []
    ok = wait_for_readiness_with_backoff(
        lambda: next(probes),
        max_attempts=5,
        initial_delay_s=0.1,
        max_delay_s=1.0,
        sleep_fn=delays.append,
    )
    assert ok is True
    assert len(delays) == 2
    assert delays[1] >= delays[0]

    # When probe never becomes ready, stops cleanly at max_attempts
    fail_delays = []
    ok_fail = wait_for_readiness_with_backoff(
        lambda: False,
        max_attempts=5,
        initial_delay_s=0.1,
        max_delay_s=1.0,
        sleep_fn=fail_delays.append,
    )
    assert ok_fail is False
    assert len(fail_delays) == 4


def test_h8_crash_recovery_sweep_marks_stuck_automation_runs_failed_idempotently(isolated_db):
    """VNX crash_recovery_sweep pattern: bounded, idempotent sweep for leftover running automation_runs."""
    from distr.core.db.automation import Automation, AutomationRun
    from distr.core.db.time import utc_now_naive
    from distr.core.workflow.dispatcher.recovery import sweep_unrecoverable_automation_runs

    sf = isolated_db["session_factory"]
    with sf() as db:
        auto = Automation(
            name="Nightly check",
            instruction="Run check",
            status="active",
        )
        db.add(auto)
        db.flush()
        stuck = AutomationRun(
            automation_id=auto.id,
            status="running",
            started_at=utc_now_naive() - timedelta(minutes=30),
        )
        db.add(stuck)
        db.commit()
        stuck_id = stuck.id

    with sf() as db:
        first = sweep_unrecoverable_automation_runs(db, limit=10)
        db.commit()
        second = sweep_unrecoverable_automation_runs(db, limit=10)
        db.commit()
        row = db.get(AutomationRun, stuck_id)

    assert stuck_id in first["swept_ids"]
    assert second["swept_ids"] == []
    assert row.status == "failed"
    assert row.completed_at is not None


def test_h9_quota_classifier_separates_402_429_401_and_llm_factory_enforces_dev_allowlist():
    """nod/model-quota.ts (Apache-2.0) classification + Flash/Gemini Neon allowlist in resolve_llm_candidates."""
    from distr.core.llm_errors import classify_provider_quota_error
    from distr.core.llm_factory import resolve_llm_candidates

    c402 = classify_provider_quota_error("OpenRouter HTTP 402 Payment Required: insufficient credits")
    assert c402["kind"] == "credits_depleted"
    assert c402["pause_queue"] is True
    assert c402["retryable"] is False

    c429 = classify_provider_quota_error("HTTP 429 Too Many Requests: rate limit exceeded")
    assert c429["kind"] == "rate_limit"
    assert c429["pause_queue"] is False
    assert c429["retryable"] is True

    c401 = classify_provider_quota_error("HTTP 401 Unauthorized: invalid_api_key")
    assert c401["kind"] == "sign_in"
    assert c401["retryable"] is False

    # Development workflow candidate resolution must block local qwen and keep Flash / Gemini Neon
    candidates = resolve_llm_candidates(
        {
            "llm_provider": "ollama",
            "ollama_model": "qwen2.5:14b",
            "dev_workflow_guard": True,
        }
    )
    assert candidates
    assert all("qwen" not in m.lower() for _, m in candidates)
    assert any("deepseek-v4.1-flash" in m.lower() or "gemini" in m.lower() for _, m in candidates)
