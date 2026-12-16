"""Debug-mode daily self-review.

Enabled only in developer debug mode (``DEBUG=True``). Runs daily at ~06:00 SAST
via launchd and on demand with "review yourself". It reads the previous SAST
calendar day from seven named sources, runs deterministic detectors, and writes
``~/.decisions/self-improve/YYYY-MM-DD.md`` + ``.jsonl``.

Two hard rules:

* raw evidence stays on this machine; only rigorously redacted, size-bounded
  evidence is sent to hosted DeepSeek (``deepseek/deepseek-v4.1-flash-1214``) to rank
  the value ideas;
* the top three findings become *advice* proposals mirrored to Telegram and
  Tensology Incoming - one identity, repeat-safe, and never an auto-applied
  code edit (no diff, no ``git apply``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from distr.core.mempalace.selfimprove import (
    config,
    review_detect,
    review_gates,
    review_sources,
    review_window as win,
)

from distr.core.secret_redaction import redact_stop_report

logger = logging.getLogger(__name__)

HOST = os.environ.get("DECISIONS_MEMPALACE_HOST_LABEL", "mac")
# One identity for every mirror: the same agent that files the frustration events.
AGENT = f"{HOST}:decisions:selfimprove"
VALUE_QUESTION = "How can I disproportionately add value to this platform?"
MAX_PROMPT_CHARS = 12000
MAX_IDEAS = 3


# ── state ────────────────────────────────────────────────────────────────────

def _load_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


@contextmanager
def _review_lock(path: Path):
    """Serialize scheduled and interactive runners for the same local state."""
    import fcntl

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with path.open("a") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield


# ── ranked ideas ─────────────────────────────────────────────────────────────

def _heuristic_ideas(findings: list[dict]) -> list[dict[str, Any]]:
    """Deterministic 1-3 ranked ideas, used when the LLM is off or unavailable."""
    ideas: list[dict[str, Any]] = []
    for n, f in enumerate(findings[:MAX_IDEAS], 1):
        ideas.append({
            "rank": n,
            "idea": f"Remove the recurring '{f['category'].replace('_', ' ')}' failure ({f['count']}x): "
                    f"{f['suggested_fix']}",
            "why": f"Severity {f['severity']}. Evidence {', '.join(f['evidence'][:2]) or 'in local logs'}.",
        })
    if not ideas:
        ideas.append({"rank": 1, "idea": "Keep the review running and widen the detector set as new signals appear.",
                      "why": "no findings for this day"})
    return ideas


def _ideas_prompt(day: str, findings: list[dict], events: list[dict]) -> str:
    """Send only detector IDs and numeric aggregates to the ranking model."""
    lines = [
        f"You review one day of an AI assistant's own operation ({day}, SAST).",
        f"Answer the question: {VALUE_QUESTION}",
        "Return only JSON with a ranked list of one to three detector IDs from the supplied candidates: "
        "{\"ranking\":[\"detector_id\"]}. The workstation will render the descriptions locally.",
        "",
        f"Detected findings ({len(findings)}):",
    ]
    for f in findings:
        if f["category"] in review_detect.CATEGORIES:
            lines.append(f"- {f['category']}: severity {int(f['severity'])}, occurrences {int(f['count'])}")
    return "\n".join(lines)[:MAX_PROMPT_CHARS]


def _parse_ranking(text: str, findings: list[dict]) -> list[dict]:
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return []
    raw = data.get("ranking") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return []
    by_category = {finding["category"]: finding for finding in findings}
    out = []
    seen = set()
    for category in raw[:MAX_IDEAS]:
        if isinstance(category, str) and category in by_category and category not in seen:
            seen.add(category)
            out.append(by_category[category])
    return out


def ranked_ideas(day: str, findings: list[dict], events: list[dict], *, use_llm: bool) -> tuple[list[dict], str]:
    """Return (1-3 ranked ideas, source). Falls back to a deterministic ranking."""
    if use_llm and findings:
        try:
            from distr.core.mempalace.selfimprove import llm

            model, text = llm.complete_review(_ideas_prompt(day, findings, events))
            ranking = _parse_ranking(text, findings)
            if ranking:
                return _heuristic_ideas(ranking), model
        except Exception:
            logger.info("self-review LLM ranking unavailable; using local ranking")
    return _heuristic_ideas(findings), "heuristic"


# ── outputs ──────────────────────────────────────────────────────────────────

def _output_paths(day: str, dry_run: bool) -> tuple[Path, Path]:
    suffix = "-dryrun" if dry_run else ""
    root = config.root()
    return root / f"{day}{suffix}.md", root / f"{day}{suffix}.jsonl"


def write_outputs(day: str, window: tuple[Any, Any], events: dict[str, list[dict]],
                  findings: list[dict], ideas: list[dict], ideas_source: str, *,
                  dry_run: bool, gate_results=(), checker_counts=None) -> tuple[Path, Path]:
    md_path, jsonl_path = _output_paths(day, dry_run)
    md_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(md_path.parent, 0o700)
    except OSError:
        pass

    counts = {name: len(events.get(name, [])) for name in review_sources.SOURCE_NAMES}
    md = [f"# Self-review {day}{' (DRY RUN)' if dry_run else ''}",
          "",
          f"Reviewed {window[0].isoformat()} to {window[1].isoformat()} (SAST).",
          "",
          f"{len(findings)} findings and {len(ideas)} ranked ideas ({ideas_source}).",
          "",
          "## Source coverage",
          "",
          *[f"- {name.replace('_', ' ')} recorded {count} events." for name, count in counts.items()],
          ""]
    for n, f in enumerate(findings, 1):
        md += [f"## {n}. {f['title'].capitalize()}",
               "",
               f"- Severity {f['severity']}. Occurrences {f['count']}.",
               f"- **Evidence** {', '.join(f['evidence']) or 'unavailable'}.",
               f"- **Suggested fix** {f['suggested_fix']}",
               f"- **File hints** {', '.join(f['file_hints']) or 'unavailable'}."]
        md.append("")
    if gate_results:
        md += ["## Previous-day gate rechecks", ""]
        for row in gate_results:
            md.append(f"- Ticket #{row['ticket']} {row['gate']} ({row['checker']}): {row['result']}.")
        for checker, count in sorted((checker_counts or {}).items()):
            md.append(f"- {checker}: {count} recorded false passes.")
        md.append("")
    md += ["## Ranked ideas", "", VALUE_QUESTION, ""]
    for idea in ideas:
        md += [f"{idea['rank']}. {idea['idea']} {idea.get('why') or ''}".rstrip(), ""]
    md_path.write_text(redact_stop_report("\n".join(md), personal_data=True), encoding="utf-8")

    lines: list[dict[str, Any]] = [{
        "type": "meta", "day": day, "window": [window[0].isoformat(), window[1].isoformat()],
        "value_question": VALUE_QUESTION, "sources": counts, "findings": len(findings),
        "ideas_source": ideas_source, "dry_run": dry_run, "false_passes_by_checker": checker_counts or {},
    }]
    for f in findings:
        lines.append({"type": "finding", "category": f["category"], "severity": f["severity"], "count": f["count"],
                      "title": f["title"], "evidence": f["evidence"], "suggested_fix": f["suggested_fix"],
                      "file_hints": f["file_hints"]})
    for idea in ideas:
        lines.append({"type": "idea", **idea})
    lines.extend({"type": "gate_recheck", **row} for row in gate_results)
    jsonl_path.write_text("".join(json.dumps(redact_stop_report(x, personal_data=True), ensure_ascii=False) + "\n" for x in lines), encoding="utf-8")
    return md_path, jsonl_path


# ── proposals (advice only, never a code edit) ───────────────────────────────

def _fingerprint(day: str, finding: dict) -> str:
    return hashlib.sha1(f"{day}:{finding['category']}:{finding['title']}".encode()).hexdigest()[:12]


def _default_notify(text: str, data: dict[str, Any]) -> bool | None:
    """Return True on confirmation, False on rejection, or None on uncertain delivery."""
    import requests

    from distr.core.integrations.relay_auth import relay_auth_headers, relay_public_base
    from distr.core.settings import load_settings_from_db

    try:
        accounts = load_settings_from_db().get("connected_accounts") or []
        paired = [row for row in accounts if isinstance(row, dict)
                  and row.get("provider") == "telegram" and row.get("app_user_id")
                  and str(row.get("user_id", "")).isdigit()]
        headers = relay_auth_headers()
    except Exception:
        return False
    if len(paired) != 1 or not headers:
        return False
    owner = paired[0]
    try:
        result = requests.post(
            relay_public_base() + "/api/telegram/notifications",
            headers=headers,
            json={"app_user_id": owner["app_user_id"], "text": text},
            timeout=15,
            allow_redirects=False,
        )
        if result.status_code in {400, 401, 403, 404, 422, 429}:
            return False
        if result.status_code != 200:
            return None
        receipt = result.json()
        if (receipt.get("success") is True
                and str(receipt.get("telegram_chat_id")) == str(owner["user_id"])
                and isinstance(receipt.get("telegram_message_id"), int)
                and receipt["telegram_message_id"] > 0):
            data["receipt"] = {"telegram_message_id": receipt["telegram_message_id"],
                               "telegram_chat_id": str(owner["user_id"])}
            return True
    except (requests.RequestException, ValueError, AttributeError):
        pass
    return None


def _default_project_id() -> int | None:
    """The Decisions project this repo belongs to, so Incoming can file the advice item. Best effort."""
    explicit = (os.environ.get("DECISIONS_SELFIMPROVE_PROJECT_ID") or "").strip()
    if explicit:
        try:
            return int(explicit)
        except ValueError:
            pass
    try:
        from distr.core.ide_bridge import find_project_for_folder

        repo_root = Path(__file__).resolve().parents[4]
        project = find_project_for_folder(str(repo_root))
        if project:
            return int(project["id"])
    except Exception:
        logger.debug("self-review could not resolve a Decisions project id", exc_info=True)
    return None


def _default_post_incoming(payload: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
    from distr.core.tensology_client import create_curated_work_request

    body = dict(payload)
    project_id = _default_project_id()
    if project_id is not None:
        body.setdefault("decisions_project_id", project_id)
    return create_curated_work_request(body, idempotency_key=idempotency_key)


def proposal_payload(day: str, finding: dict, *, rank: int) -> dict[str, Any]:
    """The Tensology Incoming item for one finding. Advice text only - no diff, no code."""
    fp = _fingerprint(day, finding)
    return {
        "origin": "decisions", "origin_ref": f"selfimprove-{day}-{fp}",
        "title": f"Self-review {day}: {finding['title']}",
        "instruction": finding["suggested_fix"],
        "description": (f"Advisory only. Category {finding['category']}, severity {finding['severity']}, "
                        f"{finding['count']} occurrences. Evidence: {', '.join(finding['evidence'][:3]) or 'local logs'}."),
        "kind": "advice", "priority": "medium",
        "rationale": f"Filed by {AGENT} from the debug self-review; nothing has been changed.",
        "identity": AGENT, "fingerprint": fp,
    }


def _proposal_text(day: str, finding: dict) -> str:
    return (f"Self-review {day}: {finding['title']} (severity {finding['severity']}, {finding['count']}x). "
            f"Suggested fix: {finding['suggested_fix']} Nothing has been changed.")


def _local_telegram_receipt(metadata):
    receipt = metadata.get("receipt") or {}
    return (isinstance(receipt, dict) and type(receipt.get("telegram_message_id")) is int
            and receipt["telegram_message_id"] > 0 and bool(receipt.get("telegram_chat_id")))


def mirror_proposals(day: str, findings: list[dict], *, dry_run: bool,
                     notify: Callable[[str, dict], Any] | None = None,
                     reconcile: Callable[[dict], bool | None] | None = None,
                     post_incoming: Callable[[dict, str], Any] | None = None,
                     ledger_path: Path | None = None) -> list[dict[str, Any]]:
    """Mirror the top findings to Telegram + Incoming once each. Repeat-safe, one identity.

    Never writes code: the record carries no diff and this function never applies one.
    """
    ledger_file = ledger_path or config.review_proposals_file()
    if dry_run:
        return [{"id": _fingerprint(day, finding), "category": finding["category"], "mirrored": False}
                for finding in findings[:3]]
    with _review_lock(ledger_file.with_suffix(".lock")):
        return _deliver_proposals(day, findings, ledger_file, notify=notify, reconcile=reconcile, post_incoming=post_incoming)


def _deliver_proposals(day: str, findings: list[dict], ledger_file: Path, *, notify, reconcile, post_incoming) -> list[dict]:
    ledger = _load_json(ledger_file)
    notify = notify or _default_notify
    reconcile = reconcile or _local_telegram_receipt
    post_incoming = post_incoming or _default_post_incoming
    out: list[dict[str, Any]] = []
    candidates = {_fingerprint(day, finding): (day, rank, finding)
                  for rank, finding in enumerate(findings[:3], 1)}
    for fp, record in ledger.items():
        if not isinstance(record, dict) or not all(key in record for key in (
                "day", "rank", "category", "title", "severity", "count", "suggested_fix", "evidence")):
            continue
        mirrored = record.get("mirrored", {})
        if not isinstance(mirrored, dict):
            continue
        if mirrored.get("telegram") is not True or not mirrored.get("incoming"):
            candidates.setdefault(fp, (record["day"], record["rank"], record))
    for fp, (proposal_day, rank, finding) in candidates.items():
        record = ledger.setdefault(fp, {"id": fp, "day": day, "rank": rank, "category": finding["category"],
                  "title": finding["title"], "severity": finding["severity"], "count": finding["count"],
                  "suggested_fix": finding["suggested_fix"], "evidence": finding["evidence"],
                  "identity": AGENT, "kind": "advice", "created": datetime.now().astimezone().isoformat(timespec="seconds")})
        mirrored = record.setdefault("mirrored", {"telegram": False, "incoming": False})
        metadata = {"identity": AGENT, "id": fp, "receipt": record.get("telegram_receipt")}
        if mirrored["telegram"] == "unconfirmed":
            try:
                receipt = reconcile(metadata)
                if receipt is True or receipt is False:
                    mirrored["telegram"] = receipt
                    _save_json(ledger_file, ledger)
            except Exception:
                logger.warning("self-review Telegram receipt lookup unavailable for %s", fp)
        if mirrored["telegram"] is False:
            mirrored["telegram"] = "unconfirmed"
            _save_json(ledger_file, ledger)
            try:
                # shortcut: a lost remote ACK can duplicate an advisory retry; use remote receipt lookup when supported.
                result = notify(_proposal_text(proposal_day, finding), metadata)
                if metadata.get("receipt"):
                    record["telegram_receipt"] = metadata["receipt"]
                if result is not None:
                    mirrored["telegram"] = bool(result)
            except Exception:
                logger.warning("self-review Telegram delivery unconfirmed for %s", fp)
            _save_json(ledger_file, ledger)
        if not mirrored["incoming"]:
            try:
                mirrored["incoming"] = bool(post_incoming(proposal_payload(proposal_day, finding, rank=rank),
                                                          f"selfimprove-{proposal_day}-{fp}"))
            except Exception:
                logger.warning("self-review Incoming mirror failed for %s", fp)
            _save_json(ledger_file, ledger)
        out.append({"id": fp, "category": finding["category"],
                    "mirrored": mirrored["incoming"] and mirrored["telegram"] is True,
                    "settled": mirrored["incoming"] and mirrored["telegram"] is True,
                    "result": dict(mirrored)})
    return out


# ── run ──────────────────────────────────────────────────────────────────────

def run(*, now: Any = None, dry_run: bool = False, force: bool = False,
        use_llm: bool | None = None, base: Path | None = None,
        rows: dict[str, list[dict]] | None = None,
        notify: Callable[[str, dict], Any] | None = None,
        reconcile: Callable[[dict], bool | None] | None = None,
        post_incoming: Callable[[dict, str], Any] | None = None,
        scheduled: bool = False) -> dict[str, Any]:
    """Run the debug self-review for the previous SAST day. Never edits code."""
    if not config.review_enabled():
        return {"skipped": "developer debug mode is off (DEBUG=True required)"}
    local_now = win.now_sast(now)
    if scheduled and not (local_now.hour == 6 and local_now.minute < 30):
        return {"skipped": "outside the scheduled 06:00 SAST window"}
    with _review_lock(config.root() / "review-run.lock"):
        return _run(local_now, dry_run=dry_run, force=force, use_llm=use_llm, base=base,
                    rows=rows, notify=notify, reconcile=reconcile, post_incoming=post_incoming)


def _run(now, *, dry_run, force, use_llm, base, rows, notify, reconcile, post_incoming) -> dict[str, Any]:
    window = win.previous_day(now)
    day = window[0].strftime("%Y-%m-%d")
    state_path = config.review_state_file()
    state = _load_json(state_path)
    if not force and not dry_run and state.get("last_day") == day:
        return {"skipped": f"already reviewed {day}", "day": day}

    events = review_sources.collect(window, base=base, rows=rows)
    flat = review_sources.all_events(events)
    gate_results = review_gates.review(events.get("lane_changes", []), config.root())
    checker_counts = review_gates.record_counts(state, day, gate_results)
    findings = review_gates.findings(gate_results) + review_detect.detect(flat)

    use_llm = (not dry_run) if use_llm is None else use_llm
    ideas, ideas_source = ranked_ideas(day, findings, flat, use_llm=use_llm)
    md_path, jsonl_path = write_outputs(
        day, window, events, findings, ideas, ideas_source, dry_run=dry_run,
        gate_results=gate_results, checker_counts=checker_counts,
    )
    proposals = mirror_proposals(day, findings, dry_run=dry_run, notify=notify, reconcile=reconcile, post_incoming=post_incoming)

    if not dry_run and all(item.get("settled") for item in proposals):
        state.update({"last_day": day, "last_run": datetime.now().astimezone().isoformat(timespec="seconds"),
                      "findings": len(findings), "md": str(md_path), "jsonl": str(jsonl_path)})
    if not dry_run:
        _save_json(state_path, state)

    return {"day": day, "dry_run": dry_run, "sources": {k: len(v) for k, v in events.items()},
            "findings": len(findings), "ideas": ideas, "ideas_source": ideas_source,
            "md": str(md_path), "jsonl": str(jsonl_path), "proposals": proposals,
            "gate_rechecks": gate_results, "false_passes_by_checker": checker_counts}
