"""Proactive Value & Hygiene Monitor for DecisionsAI Initiative.

Runs low-noise, read-only background checks that surface genuine daily value:
1. Site & Project URL Health (`scan_site_health`): checks configured project
   URLs and flags real 5xx / unreachable outages (never spams healthy sites).
2. Disk & Downloads Hygiene (`scan_disk_hygiene`): checks free disk space and
   stale large installers/archives in ~/Downloads, proposing cleanup behind
   explicit user confirmation (NEVER deletes files automatically).
3. Automation & Thread Health (`scan_automation_health`): checks recent
   scheduled automation runs for repeated failures so the owner gets one crisp,
   human-readable alert instead of silent failures.

Every finding passes through:
- initiative level gate (`observe` -> silent skip)
- quiet-hours gate (configurable, default 22:00-07:00 local)
- `distr.core.initiative.policy.evaluate(...)`
- `distr.core.initiative.suggestion_gate.gate(...)` (confidence + 1 interrupt max)
- `distr.core.initiative.notice_dedup.should_post(...)` (24h persistent dedup)
- `distr.core.initiative.suggestion_store` (mute-list respected + persisted)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import logging
import os
from pathlib import Path
import re
import shutil
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Sequence

from distr.core.initiative import notice_dedup, policy as initiative_policy, suggestion_gate, suggestion_store
from distr.core.initiative.proposed_action import ProposedAction
from distr.core.initiative.service.helpers import build_initiative_boundaries

logger = logging.getLogger("distr.core.initiative.value_monitor")

_URL_RE = re.compile(r"https?://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+", re.I)
_CLEANUP_EXTENSIONS = frozenset({".dmg", ".pkg", ".iso", ".zip", ".tar", ".gz", ".tgz", ".xz"})
_DEFAULT_INTERVAL_SEC = 30 * 60
_LAST_RUN_MONOTONIC: float = 0.0


@dataclass(frozen=True)
class ValueFinding:
    kind: str
    key: str
    title: str
    summary: str
    action_type: str
    confidence: float
    payload: dict[str, Any] = field(default_factory=dict)
    requires_confirmation: bool = True

    def as_candidate(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "key": self.key,
            "title": self.title,
            "text": self.summary,
            "action_type": self.action_type,
            "confidence": self.confidence,
            "payload": dict(self.payload),
            "requires_confirmation": self.requires_confirmation,
        }


def _is_quiet_hours(settings: dict[str, Any], *, now_hour: int | None = None) -> bool:
    if settings.get("initiative_ignore_quiet_hours"):
        return False
    try:
        start = int(settings.get("initiative_quiet_hours_start", 22))
        end = int(settings.get("initiative_quiet_hours_end", 7))
    except (TypeError, ValueError):
        start, end = 22, 7
    if start == end:
        return False
    hour = datetime.now().hour if now_hour is None else int(now_hour) % 24
    if start > end:
        return hour >= start or hour < end
    return start <= hour < end


def _collect_monitored_urls(settings: dict[str, Any], *, max_urls: int = 10) -> list[str]:
    urls: list[str] = []
    seen: set[str] = set()

    def _add(raw: Any) -> None:
        text = str(raw or "").strip()
        if not text:
            return
        for match in _URL_RE.findall(text):
            clean = match.rstrip(".,);]>\"'")
            lower = clean.lower()
            if not lower.startswith(("http://", "https://")):
                continue
            if any(host in lower for host in ("127.0.0.1", "localhost", "0.0.0.0", "example.com")):
                continue
            if lower not in seen:
                seen.add(lower)
                urls.append(clean)

    raw_setting = settings.get("monitored_urls") or settings.get("initiative_monitored_urls") or []
    if isinstance(raw_setting, str):
        for part in re.split(r"[\n,;]+", raw_setting):
            _add(part)
    elif isinstance(raw_setting, (list, tuple)):
        for item in raw_setting:
            _add(item)

    try:
        from distr.core.db import get_session
        from distr.core.db.projects import Project

        with get_session() as db:
            for proj in db.query(Project).all():
                for attr in ("url", "production_url", "site_url"):
                    _add(getattr(proj, attr, None))
                notes = str(getattr(proj, "notes", "") or "")
                for line in notes.splitlines():
                    if any(tok in line.lower() for tok in ("prod", "live", "site", "url", "health", "monitor")):
                        _add(line)
    except Exception:
        logger.debug("value_monitor: could not inspect project URLs", exc_info=True)

    return urls[:max_urls]


def _default_url_probe(url: str, timeout: float = 5.0) -> tuple[int | None, str]:
    req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "DecisionsAI-HealthCheck/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(getattr(resp, "status", 200) or 200), ""
    except urllib.error.HTTPError as exc:
        if exc.code == 405:
            # Fallback to lightweight GET when HEAD is disallowed
            req_get = urllib.request.Request(url, method="GET", headers={"User-Agent": "DecisionsAI-HealthCheck/1.0"})
            try:
                with urllib.request.urlopen(req_get, timeout=timeout) as resp:
                    return int(getattr(resp, "status", 200) or 200), ""
            except urllib.error.HTTPError as exc2:
                return int(exc2.code), str(exc2.reason or "")
            except Exception as exc2:
                return None, str(exc2)
        return int(exc.code), str(exc.reason or "")
    except Exception as exc:
        return None, str(exc)


def scan_site_health(
    urls: Sequence[str],
    *,
    probe: Callable[[str], tuple[int | None, str]] | None = None,
) -> list[ValueFinding]:
    """Check monitored HTTP/HTTPS URLs and return findings only for real outages."""
    check = probe or _default_url_probe
    findings: list[ValueFinding] = []
    for url in urls:
        code, err = check(url)
        if code is not None and code < 500:
            continue
        host = re.sub(r"^https?://", "", url, flags=re.I).split("/", 1)[0]
        detail = f"HTTP {code}" if code is not None else (err[:120] or "unreachable")
        summary = (
            f"{host} appears down right now ({detail}). "
            "Want me to check the logs or open a Development thread to investigate?"
        )
        findings.append(
            ValueFinding(
                kind="site_health",
                key=f"site_down:{host.lower()}:{code or 'err'}",
                title=f"Site outage: {host}",
                summary=summary,
                action_type="routine_task",
                confidence=0.88,
                payload={"url": url, "host": host, "status_code": code, "error": err[:200], "risk": "low"},
                requires_confirmation=False,
            )
        )
    return findings


def scan_disk_hygiene(
    *,
    downloads_dir: Path | None = None,
    min_free_gb: float = 15.0,
    min_free_pct: float = 10.0,
    stale_days: int = 30,
    min_file_mb: float = 50.0,
    min_total_reclaim_mb: float = 500.0,
    now: float | None = None,
    disk_usage_fn: Callable[[Path], Any] | None = None,
) -> list[ValueFinding]:
    """Read-only scan for low disk space and stale large installers/archives in Downloads."""
    findings: list[ValueFinding] = []
    home = Path.home()
    dl_dir = downloads_dir if downloads_dir is not None else (home / "Downloads")
    now_ts = time.time() if now is None else float(now)

    # 1. Free disk space check
    try:
        usage = (disk_usage_fn or shutil.disk_usage)(dl_dir if dl_dir.exists() else home)
        total_gb = usage.total / (1024 ** 3) if usage.total else 0.0
        free_gb = usage.free / (1024 ** 3)
        free_pct = (usage.free / usage.total * 100.0) if usage.total else 100.0
        if total_gb > 0 and (free_gb < min_free_gb or free_pct < min_free_pct):
            findings.append(
                ValueFinding(
                    kind="disk_space",
                    key=f"disk_low:{int(free_gb)}",
                    title="Low disk space",
                    summary=(
                        f"Your Mac is running low on disk space ({free_gb:.1f} GB free, {free_pct:.0f}% left). "
                        "Would you like me to scan for large caches and old installers to clean up?"
                    ),
                    action_type="file_change",
                    confidence=0.84,
                    payload={"free_gb": round(free_gb, 2), "free_pct": round(free_pct, 1)},
                    requires_confirmation=True,
                )
            )
    except Exception:
        logger.debug("value_monitor: disk usage check skipped", exc_info=True)

    # 2. Stale large installers / archives in Downloads (read-only)
    if dl_dir.is_dir():
        stale_cutoff = now_ts - stale_days * 86400
        min_bytes = int(min_file_mb * 1024 * 1024)
        stale_items: list[dict[str, Any]] = []
        try:
            for entry in os.scandir(dl_dir):
                if not entry.is_file(follow_symlinks=False):
                    continue
                suffix = Path(entry.name).suffix.lower()
                if suffix not in _CLEANUP_EXTENSIONS:
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if st.st_size >= min_bytes and st.st_mtime <= stale_cutoff:
                    stale_items.append(
                        {
                            "name": entry.name,
                            "size_mb": round(st.st_size / (1024 * 1024), 1),
                            "age_days": int((now_ts - st.st_mtime) / 86400),
                        }
                    )
        except OSError:
            pass

        stale_items.sort(key=lambda row: row["size_mb"], reverse=True)
        total_mb = sum(row["size_mb"] for row in stale_items)
        if stale_items and total_mb >= min_total_reclaim_mb:
            total_gb = total_mb / 1024.0
            top_names = ", ".join(item["name"] for item in stale_items[:3])
            bucket = max(1, int(round(total_gb)))
            findings.append(
                ValueFinding(
                    kind="disk_hygiene",
                    key=f"downloads_cleanup:{bucket}gb:{len(stale_items)}",
                    title="Downloads cleanup opportunity",
                    summary=(
                        f"You have {len(stale_items)} old installer or archive files in Downloads "
                        f"taking up {total_gb:.1f} GB (including {top_names}). "
                        "Would you like me to review them with you before moving any to Trash?"
                    ),
                    action_type="file_change",
                    confidence=0.72,
                    payload={
                        "folder": "Downloads",
                        "reclaimable_gb": round(total_gb, 2),
                        "item_count": len(stale_items),
                        "top_items": stale_items[:8],
                    },
                    requires_confirmation=True,
                )
            )
    return findings


def scan_automation_health(
    *,
    failure_threshold: int = 2,
    lookback_hours: int = 24,
) -> list[ValueFinding]:
    """Detect scheduled automations that have failed repeatedly in the recent window."""
    findings: list[ValueFinding] = []
    try:
        from datetime import timedelta
        from distr.core.db import get_session
        from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun

        cutoff = datetime.utcnow() - timedelta(hours=lookback_hours)
        with get_session() as db:
            rows = (
                db.query(AutoWorkflowRun, AutoWorkflow)
                .join(AutoWorkflow, AutoWorkflowRun.workflow_id == AutoWorkflow.id)
                .filter(AutoWorkflowRun.created_at >= cutoff)
                .order_by(AutoWorkflowRun.created_at.desc())
                .limit(200)
                .all()
            )
            grouped: dict[int, list[tuple[Any, Any]]] = {}
            for run, wf in rows:
                grouped.setdefault(int(wf.id), []).append((run, wf))

            for wf_id, pairs in grouped.items():
                recent_statuses = [str(getattr(r, "status", "") or "").lower() for r, _ in pairs[:5]]
                fail_count = sum(1 for s in recent_statuses if s in {"failed", "error", "blocked"})
                # Only alert if the MOST RECENT run is still failing and failures reached threshold
                if recent_statuses and recent_statuses[0] in {"failed", "error", "blocked"} and fail_count >= failure_threshold:
                    wf_name = str(getattr(pairs[0][1], "name", "") or "Scheduled automation").strip()
                    findings.append(
                        ValueFinding(
                            kind="automation_health",
                            key=f"automation_failing:{wf_id}:{fail_count}",
                            title=f"Failing automation: {wf_name}",
                            summary=(
                                f"Your {wf_name} automation has failed {fail_count} times in the last {lookback_hours} hours. "
                                "Want me to inspect what broke and propose a fix?"
                            ),
                            action_type="routine_task",
                            confidence=0.82,
                            payload={"workflow_id": wf_id, "name": wf_name, "recent_failures": fail_count},
                            requires_confirmation=True,
                        )
                    )
    except Exception:
        logger.debug("value_monitor: automation health scan skipped", exc_info=True)
    return findings


def run_proactive_value_cycle(
    settings: dict[str, Any] | None = None,
    *,
    urls: Sequence[str] | None = None,
    downloads_dir: Path | None = None,
    probe: Callable[[str], tuple[int | None, str]] | None = None,
    disk_usage_fn: Callable[[Path], Any] | None = None,
    include_automation_scan: bool = True,
    now_hour: int | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Run all read-only proactive value checks through policy, dedup, and suggestion gates."""
    from distr.core.initiative.policy import migrate_initiative_level

    cfg = dict(settings or {})
    level = migrate_initiative_level(str(cfg.get("initiative_level") or "operate").strip().lower())
    if level == "observe" and not force:
        return {"skipped": "observe_level", "recorded": [], "interrupts": []}
    if not force and _is_quiet_hours(cfg, now_hour=now_hour):
        return {"skipped": "quiet_hours", "recorded": [], "interrupts": []}

    boundaries = build_initiative_boundaries(cfg)
    muted_kinds: set[str] = set()
    try:
        if hasattr(suggestion_store, "muted_kinds"):
            muted_kinds = set(suggestion_store.muted_kinds())
    except Exception:
        pass

    findings: list[ValueFinding] = []
    monitored = list(urls) if urls is not None else _collect_monitored_urls(cfg)
    if monitored and "site_health" not in muted_kinds:
        findings.extend(scan_site_health(monitored, probe=probe))
    if "disk_hygiene" not in muted_kinds or "disk_space" not in muted_kinds:
        findings.extend(
            scan_disk_hygiene(
                downloads_dir=downloads_dir,
                disk_usage_fn=disk_usage_fn,
            )
        )
    if include_automation_scan and "automation_health" not in muted_kinds:
        findings.extend(scan_automation_health())

    # Evaluate every finding through the canonical initiative policy gate
    policy_approved: list[dict[str, Any]] = []
    for finding in findings:
        if finding.kind in muted_kinds:
            continue
        action = ProposedAction(
            action_type=finding.action_type,
            description=finding.summary,
            payload=dict(finding.payload),
            requires_confirmation=finding.requires_confirmation,
        )
        decision = initiative_policy.evaluate(action, level, boundaries)
        if decision == initiative_policy.PolicyDecision.SKIP:
            continue
        cand = finding.as_candidate()
        cand["policy_decision"] = decision.value
        policy_approved.append(cand)

    # Apply confidence threshold, single-interrupt cap, and 24h persistent dedup
    inbox, interrupts = suggestion_gate.gate(
        policy_approved,
        interrupt_threshold=float(cfg.get("initiative_interrupt_threshold", 0.85)),
        budget_remaining=1,
        seen=lambda key: not notice_dedup.should_post(key, fingerprint=key),
    )

    recorded: list[dict[str, Any]] = []
    for item in inbox:
        if not suggestion_store.can_record_suggestion(cfg):
            break
        if not str(item.get("text") or "").strip():
            continue
        row_id = suggestion_store.add(
            kind=item["kind"],
            text=item["text"],
            confidence=item["confidence"],
            rubric={
                "policy_decision": item.get("policy_decision"),
                "source": "value_monitor",
                "title": item.get("title") or "",
                "action_type": item.get("action_type") or "",
                "requires_confirmation": bool(item.get("requires_confirmation", True)),
                "payload": dict(item.get("payload") or {}),
            },
            provider="value_monitor",
            model="deterministic",
        )
        recorded.append({**item, "suggestion_id": row_id})

    return {
        "skipped": "",
        "findings_total": len(findings),
        "recorded": recorded,
        "interrupts": interrupts,
    }


def _safe_trash_destination(trash_dir: Path, filename: str) -> Path:
    dest = trash_dir / filename
    if not dest.exists():
        return dest
    stem = Path(filename).stem
    suffix = Path(filename).suffix
    stamp = int(time.time())
    for attempt in range(100):
        candidate = trash_dir / f"{stem}_{stamp}_{attempt}{suffix}"
        if not candidate.exists():
            return candidate
    raise FileExistsError(f"Could not allocate unique Trash name for {filename}")


def trash_stale_download_files(
    filenames: Sequence[str],
    *,
    downloads_dir: Path | None = None,
    trash_dir: Path | None = None,
) -> dict[str, Any]:
    """Safely move user-confirmed stale installer/archive files from Downloads to Trash.

    Security invariants:
    - Only single-segment basenames (no slashes, no '..', no dotfiles).
    - Only regular non-symlink files inside `downloads_dir` matching `_CLEANUP_EXTENSIONS`.
    - Moves to Trash (reversible); NEVER permanently unlinks files.
    """
    dl_root = (downloads_dir if downloads_dir is not None else (Path.home() / "Downloads")).resolve()
    tr_root = (trash_dir if trash_dir is not None else (Path.home() / ".Trash")).resolve()
    tr_root.mkdir(parents=True, exist_ok=True)

    trashed: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    reclaimed_bytes = 0
    seen: set[str] = set()

    for raw_name in filenames or []:
        name = str(raw_name or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        if "/" in name or "\\" in name or name in {".", ".."} or name.startswith("."):
            skipped.append({"name": name, "reason": "invalid_filename"})
            continue
        if Path(name).suffix.lower() not in _CLEANUP_EXTENSIONS:
            skipped.append({"name": name, "reason": "unsupported_extension"})
            continue
        src = dl_root / name
        try:
            if not src.exists() or src.is_symlink() or not src.is_file():
                skipped.append({"name": name, "reason": "not_found_or_not_file"})
                continue
            resolved_src = src.resolve()
            resolved_src.relative_to(dl_root)
        except Exception:
            skipped.append({"name": name, "reason": "outside_downloads"})
            continue

        try:
            size_bytes = resolved_src.stat().st_size
            dest = _safe_trash_destination(tr_root, name)
            shutil.move(str(resolved_src), str(dest))
            reclaimed_bytes += size_bytes
            trashed.append(
                {
                    "name": name,
                    "size_mb": round(size_bytes / (1024 * 1024), 1),
                    "trash_name": dest.name,
                }
            )
        except Exception as exc:
            logger.warning("value_monitor: failed moving %s to Trash: %s", name, exc)
            skipped.append({"name": name, "reason": "move_failed"})

    return {
        "trashed": trashed,
        "skipped": skipped,
        "reclaimed_mb": round(reclaimed_bytes / (1024 * 1024), 1),
    }


def format_value_card_telegram(item: dict[str, Any]) -> str:
    """Format a proactive value finding into crisp plain-English Telegram text."""
    rubric = item.get("rubric") if isinstance(item.get("rubric"), dict) else {}
    kind = str(item.get("kind") or "idea").strip().lower()
    title = str(item.get("title") or rubric.get("title") or "").strip()
    body = str(item.get("text") or "").strip()
    kind_labels = {
        "site_health": "Site health alert",
        "disk_hygiene": "Downloads cleanup",
        "disk_space": "Disk space warning",
        "automation_health": "Automation alert",
    }
    heading = title or kind_labels.get(kind, "Proactive suggestion")
    raw = f"{heading}: {body}" if body else heading
    # Keep prose clean: no Unicode em/en dashes, no raw local home paths
    raw = raw.replace("\u2014", " - ").replace("\u2013", "-")
    raw = re.sub(r"/Users/[^\s,;)]+", "your local folder", raw)
    raw = " ".join(raw.split())
    return f"{raw} Open Development > Incoming > Proactive to act, dismiss, or mute."


def build_investigation_brief(suggestion: dict[str, Any]) -> tuple[str, str, int | None]:
    """Build a scoped Development thread (title, prompt, matched_project_id) for a suggestion."""
    kind = str(suggestion.get("kind") or "").strip().lower()
    text = str(suggestion.get("text") or "").strip()
    rubric = suggestion.get("rubric") if isinstance(suggestion.get("rubric"), dict) else {}
    payload = rubric.get("payload") if isinstance(rubric.get("payload"), dict) else {}
    title = str(rubric.get("title") or "").strip()

    matched_project_id: int | None = None
    host = str(payload.get("host") or "").strip().lower()
    url = str(payload.get("url") or "").strip()
    if host or url:
        try:
            from distr.core.db import get_session
            from distr.core.db.projects import Project

            with get_session() as db:
                for proj in db.query(Project).all():
                    haystack = " ".join(
                        str(getattr(proj, attr, "") or "").lower()
                        for attr in ("name", "url", "production_url", "site_url", "notes")
                    )
                    if host and host in haystack:
                        matched_project_id = int(proj.id)
                        break
        except Exception:
            pass

    if kind == "site_health":
        thread_title = title or f"Investigate site outage: {host or url or 'site'}"
        detail = f"HTTP {payload.get('status_code')}" if payload.get("status_code") else str(payload.get("error") or "unreachable")
        prompt = (
            f"Proactive site monitor flagged {url or host} as down ({detail}). "
            "Check live HTTP status, inspect server/app health and recent logs, identify the root cause, "
            "and propose or apply the smallest safe fix after confirming."
        )
        return thread_title[:120], prompt, matched_project_id

    if kind == "automation_health":
        wf_name = str(payload.get("name") or "Scheduled automation").strip()
        wf_id = payload.get("workflow_id")
        failures = payload.get("recent_failures", 2)
        thread_title = title or f"Fix failing automation: {wf_name}"
        wf_ref = f" (automation #{wf_id})" if wf_id else ""
        prompt = (
            f"Scheduled automation '{wf_name}'{wf_ref} has failed {failures} times in the last 24 hours. "
            "Inspect its recent run logs and error messages, find the root cause, and propose a clean fix."
        )
        return thread_title[:120], prompt, matched_project_id

    thread_title = title or "Investigate proactive suggestion"
    prompt = f"Follow up on proactive suggestion: {text}"
    return thread_title[:120], prompt, matched_project_id


def maybe_run_proactive_value_monitor(
    settings: dict[str, Any] | None = None,
    *,
    interval_sec: float = _DEFAULT_INTERVAL_SEC,
) -> dict[str, Any]:
    """Rate-limited hook called from InitiativeCycleMixin._run_schedule_tick_background_inner."""
    global _LAST_RUN_MONOTONIC
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return {"skipped": "test_env", "recorded": [], "interrupts": []}
    now_m = time.monotonic()
    if _LAST_RUN_MONOTONIC and (now_m - _LAST_RUN_MONOTONIC) < interval_sec:
        return {"skipped": "interval_throttled", "recorded": [], "interrupts": []}
    _LAST_RUN_MONOTONIC = now_m
    result = run_proactive_value_cycle(settings)
    interrupts = result.get("interrupts") or []
    if interrupts:
        try:
            from distr.core.initiative.outcome_flow import send_telegram

            for item in interrupts[:1]:
                send_telegram(format_value_card_telegram(item), settings=settings, require_toggle=True)
        except Exception:
            logger.debug("value_monitor: telegram interrupt notification skipped", exc_info=True)
    return result
