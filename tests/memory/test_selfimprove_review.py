"""Debug-mode self-review tests: gating, SAST window, sources, detectors, outputs, schedule, mirrors.

All fixtures are synthetic; no Telegram, Incoming or network is touched.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

SAST = ZoneInfo("Africa/Johannesburg")
# 2026-10-23 07:00 SAST -> the reviewed day is 2026-10-22.
NOW = datetime(2026, 10, 23, 7, 0, tzinfo=SAST)
DAY = "2026-10-22"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / ".decisions").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("DEBUG", "true")
    monkeypatch.delenv("DECISIONS_DB_DIR", raising=False)
    monkeypatch.delenv("DECISIONS_SELFIMPROVE_REVIEW", raising=False)
    return home


def _base(home: Path) -> Path:
    return home / ".decisions"


def _write_fixtures(home: Path) -> Path:
    base = _base(home)
    (base / "logs").mkdir(parents=True, exist_ok=True)
    (base / "logs" / "decisions.log").write_text(
        "2026-10-22 09:01:00,000 - distr.core.workflow.dispatcher - WARNING - falling back to Telegram after remote push failed\n"
        "2026-10-22 09:02:00,000 - distr.core.agent.tool_audit - ERROR - Traceback: tool limit reached for the turn\n"
        "2026-10-22 09:03:00,000 - distr.core.kanban - WARNING - ran the work without a ticket or thread\n"
        "2026-10-21 09:02:00,000 - distr.core.x - INFO - yesterday, outside the window\n",
        encoding="utf-8")
    (base / "logs" / "initiative_outcome_audit.jsonl").write_text(
        json.dumps({"ts": "2026-10-22T10:00:00+02:00", "event": "proposal_accepted", "status": "accepted",
                    "project": "DecisionsAI"}) + "\n", encoding="utf-8")
    (base / "logs" / "runtime_lifecycle.jsonl").write_text(
        json.dumps({"event": "app_start", "source": "bin/start.py", "ts": "2026-10-22T08:00:00+0200"}) + "\n",
        encoding="utf-8")
    (base / "desktop_awareness.json").write_text(
        json.dumps({"captured_at": datetime(2026, 10, 22, 11, tzinfo=SAST).timestamp(),
                    "app": "Terminal", "line": "desktop: Terminal"}), encoding="utf-8")
    (base / "logs" / "telegram_websocket_detailed.log").write_text(
        "2026-10-22 12:00:00,000 connected to relay\n"
        "2026-10-22 12:03:20,000 remote_control request started\n", encoding="utf-8")
    (base / "logs" / "job_progress.jsonl").write_text(
        json.dumps({"ts": "2026-10-22T13:00:00+02:00", "job": "ticket:1", "route": "telegram",
                    "state": "running", "kind": "delivery", "text": "working on ticket 1"}) + "\n",
        encoding="utf-8")
    return base


def _rows():
    return {
        "sessions": [
            {"ts": "2026-10-22T09:00:00+02:00", "ref": "pi#1", "kind": "user", "text": "please restart decisions",
             "harness": "pi", "project": "decisionsai"},
            {"ts": "2026-10-22T09:00:05+02:00", "ref": "pi#2", "kind": "user", "text": "please restart decisions",
             "harness": "pi", "project": "decisionsai"},
            {"ts": "2026-10-22T09:01:00+02:00", "ref": "pi#3", "kind": "assistant",
             "text": "Which file do you mean?", "harness": "pi", "project": "decisionsai"},
            {"ts": "2026-10-22T09:02:00+02:00", "ref": "pi#4", "kind": "tool", "text": "boom", "is_error": True,
             "harness": "pi", "project": "decisionsai"},
        ],
        "lane_changes": [
            {"id": 1, "ticket_id": 7, "from_lane": "Backlog", "to_lane": "In Progress", "actor": "system",
             "created_at": "2026-10-22 07:00:00"},
        ],
        "thread_timers": [
            {"id": 1, "chat_id": 3, "work_item_id": 7, "started_at": "2026-10-22 07:05:00", "ended_at": "2026-10-22 09:05:00",
             "seconds": 7200, "source": "play"},
        ],
    }


# ── window ───────────────────────────────────────────────────────────────────

def test_previous_sast_calendar_day():
    from distr.core.mempalace.selfimprove import review_window as win

    start, end = win.previous_day(NOW)
    assert (start.year, start.month, start.day) == (2026, 10, 22)
    assert (end.year, end.month, end.day) == (2026, 10, 23)
    assert start.tzinfo is not None and start.utcoffset() == timedelta(hours=2)
    assert win.day_key(NOW) == DAY
    assert win.in_window("2026-10-22 23:59:59", (start, end))
    assert not win.in_window("2026-10-23 00:00:00", (start, end))
    # a naive UTC DB timestamp is read in UTC: 21:30 UTC = 23:30 SAST (in), 22:30 UTC = 00:30 SAST (out)
    assert win.in_window("2026-10-22 21:30:00", (start, end), assume="utc")
    assert not win.in_window("2026-10-22 22:30:00", (start, end), assume="utc")


def test_review_reports_and_delivers_gate_false_pass(env, monkeypatch):
    from distr.core.mempalace.selfimprove import review, review_gates

    events = _rows()
    events["lane_changes"][0]["to_lane"] = "QA"

    def replay(lanes, root):
        assert lanes[0]["fields"]["ticket_id"] == 7
        return [{
            "ticket": 7, "gate": "G4", "checker": "openai", "result": "fail",
            "evidence": lanes[0]["ref"], "false_pass": True,
        }]

    monkeypatch.setattr(review_gates, "review", replay)
    telegram, incoming = [], []
    result = review.run(
        now=NOW, use_llm=False, base=_base(env), rows=events,
        notify=lambda text, _: telegram.append(text) or True,
        post_incoming=lambda payload, _: incoming.append(payload) or {"id": 1},
    )
    assert result["false_passes_by_checker"] == {"openai": 1}
    assert "Ticket #7 G4 false pass (openai)" in telegram[0]
    assert "Ticket #7 G4 false pass (openai)" in incoming[0]["title"]
    records = [json.loads(row) for row in Path(result["jsonl"]).read_text().splitlines()]
    assert any(row["type"] == "gate_recheck" and row["false_pass"] for row in records)
    assert "Ticket #7 G4 (openai): fail." in Path(result["md"]).read_text()


# ── gating ───────────────────────────────────────────────────────────────────

def test_review_gated_on_debug_mode(env, monkeypatch):
    from distr.core.mempalace.selfimprove import config, review

    monkeypatch.setenv("DEBUG", "false")
    assert config.review_enabled() is False
    assert review.run(now=NOW, use_llm=False).get("skipped")
    monkeypatch.setenv("DEBUG", "true")
    assert config.review_enabled() is True
    monkeypatch.setenv("DECISIONS_SELFIMPROVE_REVIEW", "0")
    assert config.review_enabled() is False


def test_tool_refuses_outside_debug(env, monkeypatch):
    from distr.core.agent.tools.system.self_review import SelfReviewTool

    monkeypatch.setenv("DEBUG", "false")
    assert "debug" in SelfReviewTool()._run().lower()


# ── sources ──────────────────────────────────────────────────────────────────

def test_named_sources_complete_and_resilient(env, tmp_path):
    from distr.core.mempalace.selfimprove import review_sources

    assert set(review_sources.SOURCE_NAMES) == {
        "decisions_log", "sessions", "lane_changes", "thread_timers",
        "proposals_outcomes", "remote_telegram_desktop", "job_progress"}
    empty = review_sources.collect(_window(), base=tmp_path / "nope",
                                  rows={n: [] for n in review_sources.SOURCE_NAMES})
    assert set(empty) == set(review_sources.SOURCE_NAMES)
    assert all(v == [] for v in empty.values())


def test_default_sources_follow_their_writers(env, tmp_path, monkeypatch):
    from distr.core import paths
    from distr.core.mempalace.selfimprove import review_sources

    home = _write_fixtures(env)
    app_db = tmp_path / "app-db"
    (app_db / "logs").mkdir(parents=True)
    monkeypatch.setattr(paths, "DB_DIR", str(app_db))
    log = app_db / "logs" / "decisions.log"
    log.write_text("2026-10-22 09:01:00 - ERROR - Application log fixture\n")
    assert [event["ref"] for event in review_sources.read_decisions_log(_window())] == [f"{log}#L1"]
    assert len(review_sources.read_decisions_log(_window(), base=home)) == 3

    monkeypatch.setenv("DECISIONS_DB_DIR", str(app_db))
    stamp = "2026-10-22T13:00:00+02:00"
    (app_db / "logs" / "initiative_outcome_audit.jsonl").write_text(
        json.dumps({"ts": stamp, "event": "proposal_accepted"}) + "\n")
    approvals = home / "logs" / "selfimprove-approvals.jsonl"
    approvals.write_text(json.dumps({"ts": stamp, "action": "approved"}) + "\n")
    outcomes = review_sources.read_proposals_outcomes(_window())
    assert {event["kind"] for event in outcomes} == {"approved", "proposal_accepted"}
    (app_db / "desktop_awareness.json").write_text(json.dumps({"captured_at": stamp, "app": "Fixture"}))
    desktop = review_sources.read_remote_telegram_desktop(_window())
    assert {event["kind"] for event in desktop} == {"app_start", "desktop_awareness", "telegram", "remote"}
    assert next(event["ref"] for event in desktop if event["kind"] == "desktop_awareness") == str(
        app_db / "desktop_awareness.json")


def test_default_proposal_review_reads_incoming_lifecycle_without_payloads(env, monkeypatch):
    from contextlib import closing

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from distr.core.db import Base, IncomingProposalDismissal, IncomingProposalRestoration, IncomingProposalSnapshot
    from distr.core.mempalace.selfimprove import review_sources

    window = _window()
    start, end = review_sources._utc_bounds(window)
    with closing(create_engine("sqlite://").connect()) as connection:
        Base.metadata.create_all(connection)
        monkeypatch.setattr("distr.core.db.get_session", lambda: Session(connection))
        with Session(connection) as session:
            session.add_all([
                IncomingProposalSnapshot(key="private-record-key", snapshot="private document", created_at=start),
                IncomingProposalDismissal(key="private-record-key", conversation_key="private conversation",
                                          created_at=start, title="private title"),
                IncomingProposalRestoration(key="private-record-key", snapshot="private document", restored_at=start),
                IncomingProposalSnapshot(key="outside-day", snapshot="private document", created_at=end),
            ])
            session.commit()
        events = review_sources.read_proposals_outcomes(window)

    assert {event["kind"] for event in events} == {"proposal_captured", "proposal_dismissed", "proposal_restored"}
    assert {event["ts"] for event in events} == {window[0].isoformat()}
    assert len({event["fields"]["proposal_id"] for event in events}) == 1
    assert "private" not in json.dumps(events)


def test_application_log_does_not_drop_errors_after_a_busy_period(env, monkeypatch):
    from distr.core.mempalace.selfimprove import review_detect, review_sources

    root = _write_fixtures(env)
    monkeypatch.setattr(review_sources, "MAX_EVENTS_PER_SOURCE", 3)
    (root / "logs" / "decisions.log").write_text(
        "2026-10-22 08:03:20 - INFO - Routine update\n" * 4
        + "2026-10-22 23:59:59 - ERROR - Last-minute failure\n")
    events = review_sources.read_decisions_log(_window(), base=root)
    assert review_detect.detect_errors(events)["evidence"] == ["logs/decisions.log#L5"]


def test_startup_retains_review_logs_and_old_generations(env, tmp_path, monkeypatch):
    from distr.app import main
    from distr.core import paths
    from distr.core.log_retention import rotate_oversize_file
    from distr.core.mempalace.selfimprove import review_detect, review_sources

    root = tmp_path / "application"
    logs = root / "logs"
    logs.mkdir(parents=True)
    monkeypatch.setattr(main, "DB_DIR", str(root))
    monkeypatch.setattr(main, "CORE_DIR", str(tmp_path))
    (logs / "decisions.log.1").write_text("2026-10-22 23:58:30 - ERROR - Before restart\n")
    (logs / "decisions.log").write_text("2026-10-22 23:59:00 - ERROR - After restart\n")
    (logs / "telegram_websocket_detailed.log.1").write_text("2026-10-22 23:59:15 remote_voice fixture\n")
    for filename in ("job_progress.jsonl", "initiative_outcome_audit.jsonl",
                     "runtime_lifecycle.jsonl", "selfimprove-approvals.jsonl", "scratch.log"):
        (logs / filename).touch()

    main.clear_log_files()

    assert {path.name for path in logs.iterdir()} == {
        "decisions.log", "decisions.log.1", "telegram_websocket_detailed.log.1",
        "job_progress.jsonl", "initiative_outcome_audit.jsonl", "runtime_lifecycle.jsonl",
        "selfimprove-approvals.jsonl",
    }
    findings = review_detect.detect_errors(review_sources.read_decisions_log(_window(), base=root))
    assert findings["evidence"] == ["logs/decisions.log.1#L1", "logs/decisions.log#L1"]
    remote = review_sources.read_remote_telegram_desktop(_window(), base=root)
    assert [event["ref"] for event in remote] == [f"{logs / 'telegram_websocket_detailed.log.1'}#L1"]

    monkeypatch.setattr(main, "rotate_oversize_file", lambda path: rotate_oversize_file(path, max_bytes=1))
    monkeypatch.setattr(paths, "DB_DIR", str(root))
    main.clear_log_files()
    assert not (logs / "decisions.log").exists()
    findings = review_detect.detect_errors(review_sources.read_decisions_log(_window()))
    assert findings["evidence"] == ["logs/decisions.log.2#L1", "logs/decisions.log.1#L1"]


def _window():
    from distr.core.mempalace.selfimprove import review_window as win

    return win.previous_day(NOW)


def test_each_named_source_reads_synthetic_fixture(env):
    from distr.core.mempalace.selfimprove import review_sources

    base = _write_fixtures(env)
    events = review_sources.collect(_window(), base=base, rows=_rows())
    for name in review_sources.SOURCE_NAMES:
        assert events[name], f"source {name} produced no events"
        assert all(e["source"] == name for e in events[name])
        assert all(e.get("ref") for e in events[name])
    assert {e["fields"]["surface"] for e in events["remote_telegram_desktop"]} == {"remote", "telegram", "desktop"}


def test_native_chat_ledger_reaches_session_review(env, monkeypatch):
    from contextlib import closing

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from distr.core.db import Base
    from distr.core.db.orchestrator import OrchestratorEvent
    from distr.core.mempalace.selfimprove import review_detect, review_sources, sources

    with closing(create_engine("sqlite://").connect()) as connection:
        Base.metadata.create_all(connection)
        monkeypatch.setattr("distr.core.db.get_session", lambda: Session(connection))
        monkeypatch.setattr(sources, "files", lambda name: [])
        with Session(connection) as session:
            prompt = "Please update the synthetic charter schedule"
            fixtures = [
                (1, 101, 201, "user", "2026-10-21T22:00:00", prompt),
                (2, 101, 201, "user", "2026-10-21T22:01:00", prompt),
                (3, 102, 301, "user", "2026-10-21T22:02:00", prompt),
                (4, 101, 201, "assistant", "2026-10-21T22:03:00", "Which file do you mean?"),
                (5, 101, 202, "user", "2026-10-21T22:04:00", prompt),
                (6, 101, 203, "user", "2026-10-22T22:00:00", prompt),
            ]
            for row_id, chat_id, turn_id, role, timestamp, text in fixtures:
                session.add(OrchestratorEvent(
                    id=row_id, event_uid=f"fixture-{row_id}", source="chat",
                    event_type="worker_progress", status=role, created_at=datetime.fromisoformat(timestamp),
                    payload=json.dumps({
                        "role": role, "chat_id": chat_id, "chat_row_id": turn_id,
                        "subtype": f"chat_{role}_message", "content_preview": text,
                    }),
                ))
            session.add(OrchestratorEvent(
                id=7, event_uid="fixture-7", source="chat", event_type="worker_progress",
                status="user", created_at=datetime.fromisoformat("2026-10-21T22:05:00"),
                payload="[]",
            ))
            session.commit()

        events = review_sources.read_sessions(_window(), base=_base(env))
    assert [(event["ref"], event["kind"]) for event in events] == [
        ("db:orchestrator_events:1", "user"),
        ("db:orchestrator_events:3", "user"),
        ("db:orchestrator_events:4", "assistant"),
        ("db:orchestrator_events:5", "user"),
    ]
    assert events[0]["ts"] == "2026-10-22T00:00:00+02:00"
    assert review_detect.detect_paul_repeating_himself(events)["evidence"] == [
        "db:orchestrator_events:1", "db:orchestrator_events:5",
    ]


def test_repetition_does_not_pair_distinct_transcripts(env):
    from distr.core.mempalace.selfimprove import review_detect, review_sources

    events = review_sources.read_sessions(_window(), rows=[
        {"ts": "2026-10-22T09:00:00+02:00", "ref": "fixture:1", "role": "user",
         "text": "Please update the synthetic charter schedule", "harness": "codex", "session": "one"},
        {"ts": "2026-10-22T09:01:00+02:00", "ref": "fixture:2", "role": "user",
         "text": "Please update the synthetic charter schedule", "harness": "codex", "session": "two"},
    ])
    assert review_detect.detect_paul_repeating_himself(events) is None


def test_decisions_log_preserves_application_severity(env):
    from distr.core.mempalace.selfimprove import review_detect, review_sources

    base = _base(env)
    logs = base / "logs"
    logs.mkdir()
    log = logs / "decisions.log"
    log.write_text(
        "2026-10-22 09:01:00,000 - distr.app.worker - ERROR - Connection closed - code 17\n"
        "2026-10-22 09:02:00,000 - WARNING - Retrying request\n"
        "2026-10-22 09:03:00.000 | CRITICAL | voice:run:20 - Connection lost\n",
        encoding="utf-8",
    )
    events = review_sources.read_decisions_log(_window(), base=base)
    assert [(e["kind"], e["text"]) for e in events] == [
        ("ERROR", "Connection closed - code 17"),
        ("WARNING", "Retrying request"),
        ("CRITICAL", "voice:run:20 - Connection lost"),
    ]
    assert review_detect.detect_errors(events)["evidence"] == [
        "logs/decisions.log#L1", "logs/decisions.log#L3",
    ]


@pytest.mark.parametrize(
    ("reader_name", "filename", "historical_count", "fixture"),
    [
        ("read_decisions_log", "decisions.log", 81, "2026-10-22 09:01:00 - INFO - Fixture"),
        ("read_remote_telegram_desktop", "telegram_websocket_detailed.log", 21,
         "2026-10-22 10:01:00 remote_voice fixture"),
        ("read_job_progress", "job_progress.jsonl", 81,
         '{"ts":"2026-10-22T09:00:00+02:00","job":"fixture","text":"Delivered"}'),
    ],
)
def test_readers_reach_previous_day_after_large_historical_prefix(
    env, reader_name, filename, historical_count, fixture,
):
    from distr.core.mempalace.selfimprove import review_sources

    base = _base(env)
    logs = base / "logs"
    logs.mkdir()
    historical_line = "2026-10-21 09:01:00 - INFO - " + "x" * 100_000
    if filename.endswith(".jsonl"):
        historical_line = json.dumps({"ts": "2026-10-21T09:01:00+02:00", "text": "x" * 100_000})
    path = logs / filename
    path.write_text((historical_line + "\n") * historical_count + fixture + "\n", encoding="utf-8")
    events = getattr(review_sources, reader_name)(_window(), base=base)
    assert [event["ref"] for event in events] == [f"{path}#L{historical_count + 1}"]


# ── detectors ────────────────────────────────────────────────────────────────

def test_delivery_review_ignores_edits_and_distinguishes_runs_and_payloads(tmp_path, monkeypatch):
    from distr.core.initiative import job_progress
    from distr.core.mempalace.selfimprove import review_detect, review_sources

    monkeypatch.setenv("DECISIONS_DB_DIR", str(tmp_path))
    monkeypatch.setenv("DECISIONS_JOB_PROGRESS_LOG", "1")
    prefix = "private fixture " * 20
    deliveries = [
        ("run-1", "remote", "update", prefix + " first"),
        ("run-1", "telegram", "send", prefix + " second"),
        ("run-1", "telegram", "edit", prefix + " second"),
        ("run-2", "telegram", "send", prefix + " second"),
        ("run-1", "remote", "update", prefix + " first"),
    ]
    for run, route, action, body in deliveries:
        job_progress._log_delivery("ticket:1", run, route, action, "running", body)
    path = job_progress.delivery_log_path()
    raw = path.read_text()
    assert "private fixture" not in raw
    rows = [{**json.loads(line), "ts": "2026-10-22T13:00:00+02:00", "ref": str(n)}
            for n, line in enumerate(raw.splitlines(), 1)]
    assert review_detect.detect_duplicate_deliveries(
        review_sources.read_job_progress(_window(), rows=rows)) is None

    job_progress._log_delivery("ticket:1", "run-1", "telegram", "send", "running", "changed text")
    job_progress._log_delivery("ticket:1", "run-1", "telegram", "edit", "failed", prefix + " first")
    rows = [{**json.loads(line), "ts": "2026-10-22T13:00:00+02:00"}
            for line in path.read_text().splitlines()]
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    events = review_sources.read_job_progress(_window(), base=tmp_path)
    assert set(review_detect.detect_duplicate_deliveries(events)["evidence"]) == {
        "logs/job_progress.jsonl#L1", "logs/job_progress.jsonl#L2",
        "logs/job_progress.jsonl#L6", "logs/job_progress.jsonl#L7",
    }
    assert review_detect.detect_errors(events)["evidence"] == ["logs/job_progress.jsonl#L7"]


def test_detector_categories_complete_and_each_fires(env):
    from distr.core.mempalace.selfimprove import review_detect, review_sources

    assert set(review_detect.CATEGORIES) == {
        "wrong_or_fallback_dispatch", "work_outside_ticket_thread_timer", "skipped_approval_gate",
        "unclear_or_needless_asks", "paul_repeating_himself", "stt_phrase_misses", "tool_cap_hits",
        "stalls", "model_downgrades", "duplicate_deliveries", "errors"}
    base = _write_fixtures(env)
    rows = _rows()
    rows["job_progress"] = [
        {"ts": "2026-10-22T13:00:00+02:00", "job": "ticket:1", "text": "same line", "route": "telegram"},
        {"ts": "2026-10-22T13:01:00+02:00", "job": "ticket:1", "text": "same line", "route": "telegram"},
    ]
    rows["sessions"] += [
        {"ts": "2026-10-22T09:03:00+02:00", "kind": "user", "text": "didn't catch that phrase", "source": "sessions"},
        {"ts": "2026-10-22T09:04:00+02:00", "kind": "user", "text": "it stalled and timed out", "source": "sessions"},
        {"ts": "2026-10-22T09:05:00+02:00", "kind": "assistant", "text": "applied without approval",
         "source": "sessions"},
        {"ts": "2026-10-22T09:06:00+02:00", "kind": "assistant", "text": "fell back to a free model",
         "source": "sessions"},
    ]
    flat = review_sources.all_events(review_sources.collect(_window(), base=base, rows=rows))
    found = {f["category"] for f in review_detect.detect(flat)}
    missing = set(review_detect.CATEGORIES) - found
    assert not missing, f"detectors did not fire: {missing}"


def test_lane_review_requires_an_overlapping_timer_for_the_same_ticket():
    from distr.core.mempalace.selfimprove import review_detect, review_sources

    start = "2026-10-21T22:03:00"
    lanes = review_sources.read_lane_changes(_window(), rows=[
        {"id": 1, "ticket_id": 10, "to_lane": "In Progress", "created_at": start},
        {"id": 2, "ticket_id": 20, "to_lane": "In Progress", "created_at": start},
        {"id": 3, "ticket_id": 20, "to_lane": "QA", "created_at": "2026-10-21T22:10:00"},
        {"id": 4, "ticket_id": 30, "to_lane": "QA", "created_at": start},
        {"id": 5, "ticket_id": 40, "to_lane": "In Progress", "created_at": start},
    ])
    timers = review_sources.read_thread_timers(_window(), rows=[
        {"id": 1, "chat_id": 101, "ticket_id": 10, "started_at": "2026-10-21T21:55:00",
         "ended_at": "2026-10-21T22:20:00", "seconds": 1500},
        {"id": 2, "chat_id": 201, "ticket_id": 20, "started_at": "2026-10-21T22:11:00",
         "ended_at": "2026-10-21T22:25:00", "seconds": 840},
        {"id": 3, "chat_id": 501, "ticket_id": 50, "started_at": start,
         "ended_at": "2026-10-21T22:15:00", "seconds": 720},
    ])
    finding = review_detect.detect_work_outside_ticket_thread_timer(lanes + timers)
    assert finding["evidence"] == [
        "db:kanban_ticket_lane_history:2", "db:kanban_ticket_lane_history:5",
    ]


def test_thread_timer_reader_joins_ticket_and_keeps_running_timers(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from sqlalchemy.pool import NullPool

    from distr.core.db import Base
    from distr.core.db.workflow import DevelopmentTimeEntry, DevelopmentWorkItem
    from distr.core.mempalace.selfimprove import review_sources

    with create_engine("sqlite://", poolclass=NullPool).connect() as connection:
        Base.metadata.create_all(connection)
        monkeypatch.setattr("distr.core.db.get_session", lambda: Session(connection))
        with Session(connection) as session:
            session.add_all([
                DevelopmentWorkItem(id=1, chat_id=101, identity_key="fixture-1", local_ticket_id=10),
                DevelopmentWorkItem(id=2, chat_id=201, identity_key="fixture-2", local_ticket_id=20,
                                    time_paused=False, time_started_at=datetime.fromisoformat("2026-10-21T21:40:00")),
                DevelopmentWorkItem(id=3, chat_id=301, identity_key="fixture-3", local_ticket_id=30,
                                    time_paused=False, time_started_at=datetime.fromisoformat("2026-10-22T22:00:00")),
                DevelopmentTimeEntry(id=1, work_item_id=1, chat_id=101, seconds=2400,
                                     started_at=datetime.fromisoformat("2026-10-21T21:30:00"),
                                     ended_at=datetime.fromisoformat("2026-10-21T22:10:00")),
                DevelopmentTimeEntry(id=2, work_item_id=1, chat_id=101, seconds=600,
                                     started_at=datetime.fromisoformat("2026-10-21T21:30:00"),
                                     ended_at=datetime.fromisoformat("2026-10-21T21:40:00")),
            ])
            session.commit()
        events = review_sources.read_thread_timers(_window())
    assert [(e["ref"], e["fields"]["ticket_id"], e["ts"]) for e in events] == [
        ("db:development_time_entries:1", 10, "2026-10-21T23:30:00+02:00"),
        ("db:development_work_items:2", 20, "2026-10-21T23:40:00+02:00"),
    ]


def test_detectors_are_ranked_by_severity_then_count():
    from distr.core.mempalace.selfimprove import review_detect

    events = [
        {"source": "decisions_log", "ref": "a", "kind": "ERROR", "text": "applied without approval", "fields": {}},
        {"source": "decisions_log", "ref": "b", "kind": "INFO", "text": "which file do you mean", "fields": {}},
    ]
    findings = review_detect.detect(events)
    assert findings[0]["category"] == "skipped_approval_gate"
    assert findings[0]["severity"] >= findings[-1]["severity"]


# ── outputs + idempotency ────────────────────────────────────────────────────

def test_review_writes_dated_md_and_jsonl(env):
    from distr.core.mempalace.selfimprove import review

    base = _write_fixtures(env)
    out = review.run(now=NOW, use_llm=False, base=base, rows=_rows(),
                     notify=lambda *a: True, post_incoming=lambda *a: {"id": 1})
    assert out["day"] == DAY and out["findings"] >= 1
    md = Path(out["md"])
    jsonl = Path(out["jsonl"])
    assert md.name == f"{DAY}.md" and jsonl.name == f"{DAY}.jsonl"
    text = md.read_text(encoding="utf-8")
    assert "Suggested fix" in text and "File hints" in text
    lines = [json.loads(l) for l in jsonl.read_text(encoding="utf-8").splitlines()]
    assert lines[0]["type"] == "meta" and lines[0]["value_question"].startswith("How can I")
    findings = [l for l in lines if l["type"] == "finding"]
    assert findings and all(f["evidence"] and f["suggested_fix"] and f["file_hints"] for f in findings)
    ideas = [l for l in lines if l["type"] == "idea"]
    assert 1 <= len(ideas) <= 3
    assert [i["rank"] for i in ideas] == list(range(1, len(ideas) + 1))


def test_review_is_idempotent_per_sast_day(env):
    from distr.core.mempalace.selfimprove import review

    base = _write_fixtures(env)
    first = review.run(now=NOW, use_llm=False, base=base, rows=_rows(), notify=lambda *a: True,
                       post_incoming=lambda *a: {"id": 1})
    assert not first.get("skipped")
    second = review.run(now=NOW, use_llm=False, base=base, rows=_rows(), notify=lambda *a: True,
                        post_incoming=lambda *a: {"id": 1})
    assert second.get("skipped") == f"already reviewed {DAY}"
    # force re-runs, and the mirror stays repeat-safe
    forced = review.run(now=NOW, force=True, use_llm=False, base=base, rows=_rows(),
                        notify=lambda *a: True, post_incoming=lambda *a: {"id": 1})
    assert forced["day"] == DAY


# ── schedule wiring ──────────────────────────────────────────────────────────

def test_six_am_sast_plist_and_installer_wiring():
    root = Path(__file__).resolve().parents[2]
    tmpl = (root / "distr/core/mempalace/resources/launchd/"
            "com.tensology.decisions-selfimprove-review.plist.template").read_text(encoding="utf-8")
    assert "<key>StartInterval</key><integer>300</integer>" in tmpl
    assert "<string>--scheduled</string>" in tmpl
    assert "<string>review</string>" in tmpl
    installer = (root / "distr/core/mempalace/installer.py").read_text(encoding="utf-8")
    assert "REVIEW_LABEL" in installer and "com.tensology.decisions-selfimprove-review" in installer


def test_scheduled_window_uses_sast_not_host_time(env, monkeypatch):
    from distr.core.mempalace.selfimprove import review

    monkeypatch.setattr(review, "_run", lambda *args, **kwargs: {"ran": True})
    assert review.run(now="2026-10-23T03:59:00Z", scheduled=True).get("skipped")
    assert review.run(now="2026-10-23T04:00:00Z", scheduled=True) == {"ran": True}
    assert review.run(now="2026-10-23T04:30:00Z", scheduled=True).get("skipped")


# ── proposals: repeat-safe, one identity, no code edits ──────────────────────

def test_proposal_mirror_repeat_safe_one_identity(env, tmp_path):
    from distr.core.mempalace.selfimprove import review

    findings = [
        {"category": "errors", "title": "errors", "severity": 3, "count": 2, "evidence": ["a", "b"],
         "samples": [], "suggested_fix": "fix it", "file_hints": ["x.py"]},
        {"category": "stalls", "title": "stalls", "severity": 3, "count": 1, "evidence": ["c"],
         "samples": [], "suggested_fix": "heartbeat", "file_hints": ["y.py"]},
        {"category": "tool_cap_hits", "title": "tool cap", "severity": 2, "count": 1, "evidence": ["d"],
         "samples": [], "suggested_fix": "split", "file_hints": ["z.py"]},
        {"category": "errors", "title": "fourth", "severity": 1, "count": 1, "evidence": ["e"],
         "samples": [], "suggested_fix": "n/a", "file_hints": []},
    ]
    calls = {"notify": [], "incoming": []}
    ledger = tmp_path / "review-proposals.json"

    def notify(text, data):
        calls["notify"].append((text, data))
        return True

    def post(payload, key):
        calls["incoming"].append((payload, key))
        return {"id": len(calls["incoming"])}

    first = review.mirror_proposals(DAY, findings, dry_run=False, notify=notify, post_incoming=post,
                                    ledger_path=ledger)
    second = review.mirror_proposals(DAY, findings, dry_run=False, notify=notify, post_incoming=post,
                                     ledger_path=ledger)
    assert len(first) == 3 and len(second) == 3  # only the top three
    assert len(calls["notify"]) == 3 and len(calls["incoming"]) == 3  # repeat-safe
    assert all(p["identity"] == review.AGENT for p, _ in calls["incoming"])
    assert all(data["identity"] == review.AGENT for _, data in calls["notify"])
    assert all("diff" not in rec for rec in json.loads(ledger.read_text()).values())


def test_review_never_applies_a_patch(env, monkeypatch):
    from distr.core.mempalace.selfimprove import review

    base = _write_fixtures(env)

    def _boom(*a, **k):
        raise AssertionError("the self-review must never apply a patch")

    monkeypatch.setattr("distr.core.mempalace.selfimprove.approvals.approve", _boom)
    out = review.run(now=NOW, use_llm=False, base=base, rows=_rows(),
                     notify=lambda *a: True, post_incoming=lambda *a: {"id": 1})
    assert out["findings"] >= 1
    assert not list(_base(env).glob("**/*.diff")) and not list(_base(env).glob("**/*.patch"))


# ── redaction + bounding of the hosted prompt ────────────────────────────────

def test_llm_prompt_is_redacted_and_bounded():
    from distr.core.mempalace.selfimprove import review

    finding = {"category": "errors", "title": "errors", "severity": 3, "count": 1,
               "evidence": ["a"], "samples": ["mail paul@example.com key sk-ABCDEFGHIJKLMNOPQRSTUV"], "suggested_fix": "x",
               "file_hints": []}
    events = [{"source": "sessions", "ref": "r", "kind": "user", "text": "z" * 50_000, "fields": {}}]
    prompt = review._ideas_prompt(DAY, [finding], events)
    assert "paul@example.com" not in prompt
    assert "sk-ABCDEFGHIJKLMNOPQRSTUV" not in prompt
    assert len(prompt) <= review.MAX_PROMPT_CHARS


def test_source_and_model_free_text_stays_out_of_all_outputs(env, monkeypatch):
    from distr.core.mempalace.selfimprove import llm, review

    sentinel = "Fixture Person | 1981-02-03 | Ab123456 | pretend-opaque-secret"
    captures = []
    def complete(prompt):
        captures.append(prompt)
        return "deepseek/deepseek-v4.1-flash", json.dumps(
            {"ranking": ["errors", sentinel], "ignored": sentinel},
        )
    monkeypatch.setattr(llm, "complete_review", complete)
    rows = {source: [] for source in review.review_sources.SOURCE_NAMES}
    rows["sessions"] = [{"ts": "2026-10-22T13:00:00+02:00", "role": "tool",
                         "is_error": True, "ref": f"/tmp/{sentinel}#L1", "text": f"Error: {sentinel}"}]
    out = review.run(now=NOW, use_llm=True, rows=rows, base=_base(env),
                     notify=lambda text, meta: captures.append(text) or True,
                     post_incoming=lambda data, key: captures.append(json.dumps(data)) or {"id": 1})
    assert out["ideas_source"] == "deepseek/deepseek-v4.1-flash"
    saved = "\n".join(captures + [Path(out["md"]).read_text(), Path(out["jsonl"]).read_text()])
    assert all(fragment.strip() not in saved for fragment in sentinel.split("|"))
    assert review.VALUE_QUESTION in saved and "sessions:" in saved


def test_proposal_channels_recover_independently_and_retry_unreceipted_telegram(env, tmp_path):
    from distr.core.mempalace.selfimprove import review

    finding = {"category": "errors", "title": "errors", "severity": 3, "count": 2,
               "evidence": [], "suggested_fix": "inspect terminal receipts", "file_hints": ["runner.py"]}
    telegram_calls, incoming_calls = [], []
    def send(text, meta):
        telegram_calls.append(meta["id"])
        return None
    def post(data, key):
        incoming_calls.append((data["origin_ref"], key))
        return len(incoming_calls) > 1
    opts = {"dry_run": False, "notify": send, "post_incoming": post, "ledger_path": tmp_path / "ledger.json"}
    first = review.mirror_proposals(DAY, [finding], **opts)
    second = review.mirror_proposals(DAY, [finding], **opts)
    assert first[0]["settled"] is False
    # Spec 03 item 5a: an uncertain Telegram delivery never settles the day.
    assert second[0]["settled"] is False and second[0]["mirrored"] is False
    assert second[0]["result"] == {"telegram": "unconfirmed", "incoming": True}
    assert len(telegram_calls) == 2 and len(incoming_calls) == 2 and incoming_calls[0] == incoming_calls[1]


def test_headless_telegram_requires_a_receipt_for_the_paired_owner(env, monkeypatch):
    import requests

    from distr.core.mempalace.selfimprove import review

    monkeypatch.setattr("distr.core.settings.load_settings_from_db", lambda: {
        "connected_accounts": [{"provider": "telegram", "user_id": "100", "app_user_id": "synthetic-owner"}],
    })
    monkeypatch.setattr("distr.core.integrations.relay_auth.relay_auth_headers", lambda: {"X-Test": "fixture"})
    monkeypatch.setattr("distr.core.integrations.relay_auth.relay_public_base", lambda: "https://relay.invalid")
    calls = []
    class Receipt:
        status_code = 200
        def json(self):
            return {"success": True, "telegram_chat_id": 100 if len(calls) == 1 else 101,
                    "telegram_message_id": 1}
    def send(url, **kwargs):
        calls.append((url, kwargs))
        return Receipt()
    monkeypatch.setattr(requests, "post", send)
    assert review._default_notify("Synthetic finding", {}) is True
    assert review._default_notify("Synthetic finding", {}) is None
    assert calls[0][0] == "https://relay.invalid/api/telegram/notifications"
    assert calls[0][1]["json"]["app_user_id"] == "synthetic-owner"


def test_deepseek_model_default():
    from distr.core.mempalace.selfimprove import config

    assert config.review_model() == "deepseek/deepseek-v4.1-flash"


# ── natural on-demand entry point ────────────────────────────────────────────

def test_review_yourself_forces_the_tool():
    from distr.core.agent.tool_intents import forced_tool_names_for_text

    assert "self_review" in forced_tool_names_for_text("review yourself")
    assert "self_review" in forced_tool_names_for_text("can you run a self-review of yesterday")
    assert "self_review" not in forced_tool_names_for_text("open the file manager")
    assert "self_review" not in forced_tool_names_for_text("what went wrong with the build?")


def test_tool_is_registered():
    from distr.core.agent.tools.loader import TOOL_DESCRIPTIONS, TOOL_REGISTRY

    assert TOOL_REGISTRY["SelfReviewTool"] == ("system.self_review", "SelfReviewTool")
    assert "review yourself" in TOOL_DESCRIPTIONS["SelfReviewTool"].lower()


def test_on_demand_tool_loads_and_writes_a_preview(env, monkeypatch):
    from distr.core.agent.tool_intents import forced_tool_names_for_text
    from distr.core.agent.tools import loader
    from distr.core.mempalace.selfimprove import review

    base = _write_fixtures(env)
    monkeypatch.setattr(review.win, "now_sast", lambda now: NOW)
    monkeypatch.setattr(review.review_sources, "default_base", lambda: base)

    def unexpected_delivery(*_args):
        pytest.fail("A preview must not deliver proposals")

    monkeypatch.setattr(review, "_default_notify", unexpected_delivery)
    monkeypatch.setattr(review, "_default_post_incoming", unexpected_delivery)
    definitions = dict(loader._get_tool_definitions())
    tool = loader._get_tool_class("SelfReviewTool")(**definitions["SelfReviewTool"])
    assert tool.name in forced_tool_names_for_text("review yourself")

    answer = tool.invoke({"dry_run": True})
    assert f"Self-review for {DAY}" in answer
    assert "Mirrored 0 advice proposal(s)" in answer
    md_path, jsonl_path = review._output_paths(DAY, dry_run=True)
    assert review.VALUE_QUESTION in md_path.read_text()
    assert jsonl_path.read_text().strip()
    assert not review.config.review_proposals_file().exists()
