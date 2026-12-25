"""Phase 9 continuous operations.

Nightly loop: behaviour suite + skill evals + scorecard (+ optional benchmark) → upstream
skill drift diff → deprecated-model scan → auto-open remediation cards → release gate.
Also builds the macOS LaunchAgent schedule (written only on explicit install) and exposes
the read-only status used by the `decisions ops` CLI.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import re
import sys
import uuid
from contextlib import redirect_stdout
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable

PROJECT_ROOT = Path(__file__).resolve().parents[3]

# Models that should no longer be suggested as current (a mention in an explicit
# "retired/deprecated" guardrail is fine and not flagged).
DEPRECATED_MODELS = (
    "gemini-1.0", "gemini-1.5-pro", "gemini-1.5-flash", "gemini-pro-vision", "text-bison",
    "gemini-pro", "gpt-4-0314", "claude-2.1", "claude-2",
)
_DEPRECATION_CONTEXT = re.compile(
    r"(?i)(\b(retired|deprecated|legacy|superseded|no longer|removed|replaced by|do not use|avoid)\b"
    r"|bucket|quota|token ?limit|parameter|config key|feature flag)")


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _load_script(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _cards_inbox() -> Path:
    try:
        from distr.core.trust.receipts import trust_root

        return trust_root() / "ops_cards.jsonl"
    except Exception:
        return PROJECT_ROOT / ".decisions" / "ops_cards.jsonl"


def _existing_card_keys(inbox: Path) -> set[str]:
    keys: set[str] = set()
    if inbox.is_file():
        for line in inbox.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                row = json.loads(line)
            except ValueError:
                continue
            if isinstance(row, dict) and row.get("key"):
                keys.add(str(row["key"]))
    return keys


def list_ops_cards() -> list[dict[str, Any]]:
    inbox = _cards_inbox()
    if not inbox.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in inbox.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def open_cards_for(
    items: list[dict[str, Any]],
    *,
    card_creator: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    """Open one remediation card per item (deduped by key); default sink is the ops inbox."""
    inbox = _cards_inbox()
    existing = _existing_card_keys(inbox) if not dry_run else set()
    created: list[dict[str, Any]] = []
    for item in items or []:
        key = f"{item.get('kind')}:{item.get('skill') or item.get('model') or item.get('location')}:{item.get('detail', '')[:80]}"
        record = {
            "card_id": "ops-" + uuid.uuid4().hex[:10],
            "key": key,
            "title": f"[{item.get('kind', 'ops')}] {item.get('skill') or item.get('model') or item.get('location') or ''}",
            "body": str(item.get("detail") or item.get("remediation") or ""),
            "kind": str(item.get("kind") or "ops"),
            "skill": item.get("skill"),
            "model": item.get("model"),
            "detail": item.get("detail"),
            "status": "todo",
            "created_at": _now(),
        }
        if card_creator is not None:
            result = card_creator(record)
            if isinstance(result, dict) and result.get("deduped"):
                continue
            created.append({**record, **(result if isinstance(result, dict) else {})})
            continue
        if dry_run:
            if key in existing:
                continue
            existing.add(key)
            created.append({"deduped": False, **record})
            continue
        if key in existing:
            continue
        existing.add(key)
        inbox.parent.mkdir(parents=True, exist_ok=True)
        with inbox.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True, default=str) + "\n")
        created.append(record)
    return created


def upstream_skill_drift(root: str | Path, *, refs_root: str | Path | None = None) -> dict[str, Any]:
    """Compare locked upstream skill hashes with the reference clones (upstream changed/removed)."""
    base = Path(root).expanduser().resolve()
    refs = Path(refs_root) if refs_root else base / "references"
    lock_path = base / "skills-lock.json"
    if not lock_path.is_file():
        return {"checked": 0, "items": [], "skipped": "no skills-lock.json"}
    try:
        lock = json.loads(lock_path.read_text(encoding="utf-8")).get("skills") or {}
    except Exception:
        return {"checked": 0, "items": [], "skipped": "unreadable skills-lock.json"}
    from distr.core.skills.importer import dir_hash

    items: list[dict[str, Any]] = []
    checked = 0
    for skill_id, entry in sorted(lock.items()):
        if not isinstance(entry, dict):
            continue
        source_path = str(entry.get("sourcePath") or "")
        if not source_path:
            continue
        repo_key = Path(source_path).parts[0]
        if not (refs / repo_key).is_dir():
            # lock entries pointing at external/synthetic sources (not a reference clone) are skipped
            continue
        checked += 1
        upstream = refs / source_path
        if not upstream.is_dir():
            items.append({"kind": "upstream_removed", "skill": skill_id, "location": source_path,
                          "detail": f"upstream skill removed at {source_path}",
                          "remediation": "archive or replace the local skill, then update the lockfile"})
            continue
        try:
            current = dir_hash(upstream)
        except Exception as exc:  # noqa: BLE001
            items.append({"kind": "upstream_unreadable", "skill": skill_id, "location": source_path,
                          "detail": f"cannot hash upstream: {exc}", "remediation": "re-clone the reference repo"})
            continue
        recorded = str(entry.get("computedHash") or "")
        if recorded and current != recorded:
            items.append({"kind": "upstream_changed", "skill": skill_id, "location": source_path,
                          "detail": f"upstream hash {recorded[:12]} → {current[:12]}",
                          "remediation": "review the upstream diff and run `decisions skills update <id>`",
                          "upstream_hash": current, "recorded_hash": recorded,
                          "local_overrides": bool(entry.get("localOverrides"))})
    return {"checked": checked, "changed": sum(1 for i in items if i["kind"] == "upstream_changed"),
            "removed": sum(1 for i in items if i["kind"] == "upstream_removed"), "items": items}


def deprecated_model_hits(root: str | Path | None = None) -> list[dict[str, Any]]:
    """Scan skills for deprecated model ids used without an explicit deprecation warning."""
    base = Path(root or PROJECT_ROOT).expanduser().resolve()
    skills_dir = base / "skills"
    if not skills_dir.is_dir():
        return []
    patterns = [(model, re.compile(rf"(?<![a-z0-9.-]){re.escape(model)}(?![a-z0-9.-])")) for model in DEPRECATED_MODELS]
    hits: list[dict[str, Any]] = []
    for skill_dir in sorted(skills_dir.iterdir(), key=lambda p: p.name.lower()):
        md = skill_dir / "SKILL.md"
        if not md.is_file():
            continue
        try:
            lines = md.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for number, line in enumerate(lines, start=1):
            if _DEPRECATION_CONTEXT.search(line):
                continue
            for model, pattern in patterns:
                if pattern.search(line):
                    hits.append({"kind": "deprecated_model", "skill": skill_dir.name, "model": model,
                                 "line": number, "detail": f"skill proposes deprecated model {model}",
                                 "remediation": "update the skill to a current model id or mark it retired"})
                    break
    return hits


def catalog_prune_candidates(rows: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    from distr.core.skills.federation import federated_catalog

    catalog = rows if rows is not None else federated_catalog()
    redundant = sorted(r["id"] for r in catalog if r.get("proficiency") == "redundant")
    untested_ecc = sorted(r["id"] for r in catalog if r.get("origin") == "ecc" and r.get("proficiency") == "untested")
    return {"redundant": redundant, "untested_ecc_count": len(untested_ecc),
            "untested_ecc_sample": untested_ecc[:20], "total": len(catalog)}


def run_nightly_ops(
    root: str | Path | None = None,
    *,
    dry_run: bool = False,
    with_bench: bool = False,
    nightly_report: dict[str, Any] | None = None,
    card_creator: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    write_evidence: bool = True,
) -> dict[str, Any]:
    """Run the full nightly ops loop and write the dated evidence report."""
    base = Path(root or PROJECT_ROOT).expanduser().resolve()
    if dry_run:
        return {
            "suite": "continuous_ops",
            "dry_run": True,
            "generated_at": _now(),
            "date": date.today().isoformat(),
            "plan": ["nightly_evals (behaviour + skills + scorecard" + (", bench" if with_bench else "") + ")",
                     "upstream skill drift diff", "deprecated model scan",
                     "harvest judgment corpus (gold + triage)", "verify published packs signatures",
                     "attach latest DHB benchmark report",
                     "open remediation cards for drift/model/pack items", "release gate"],
            "cards_created": [],
            "release_blocked": None,
        }
    nightly = nightly_report
    if nightly is None:
        module = _load_script("nightly_evals", base / "scripts" / "nightly_evals.py")
        buf = io.StringIO()
        argv = ["--json", "--out", str(base / "docs" / "release-evidence" / f"{date.today().isoformat()}-nightly.json")]
        if with_bench:
            argv.append("--with-bench")
        with redirect_stdout(buf):
            module.main(argv)
        nightly = json.loads(buf.getvalue())

    upstream = upstream_skill_drift(base)
    deprecated = deprecated_model_hits(base)

    judgment = {"recorded": 0, "skipped": 0, "corpus_records": None}
    try:
        from distr.core.judgment.corpus import corpus_stats, harvest_judgments

        harvested = harvest_judgments(include_weak_labels=False)
        judgment = {"recorded": harvested.get("recorded", 0), "skipped": harvested.get("skipped", 0),
                    "corpus_records": corpus_stats().get("records")}
    except Exception as exc:  # noqa: BLE001
        judgment["error"] = str(exc)[:120]

    packs_report = {"published": 0, "verified": 0, "bad": []}
    try:
        from distr.core.packs.pack import list_packs

        published = list_packs()
        bad = [{"pack_id": p.get("id"), "issues": p.get("issues") or []}
               for p in published if not p.get("verified")]
        packs_report = {"published": len(published), "verified": len(published) - len(bad), "bad": bad}
    except Exception as exc:  # noqa: BLE001
        packs_report["error"] = str(exc)[:120]
    packs_ok = not packs_report.get("bad")

    dhb_report: dict[str, Any] = {"available": False}
    try:
        from distr.core.evals.dhb import latest_report

        latest = latest_report()
        if latest:
            full = next((r for r in latest.get("rows") or []
                         if r.get("harness") == "decisionsai" and r.get("model") == "hybrid-router"), None)
            dhb_report = {"available": True, "ok": latest.get("ok"),
                          "reproducible": (latest.get("reproducibility") or {}).get("reproducible"),
                          "full_overall": (full or {}).get("overall"),
                          "external_rows": latest.get("external_rows", 0)}
    except Exception as exc:  # noqa: BLE001
        dhb_report["error"] = str(exc)[:120]

    pack_items = [{"kind": "pack_unverified", "skill": b["pack_id"],
                   "detail": "pack verification failed: " + "; ".join(str(i) for i in b.get("issues") or [])[:160],
                   "remediation": "re-sign the pack or fix tampered files before publishing"}
                  for b in packs_report.get("bad") or []]
    items = list(upstream.get("items") or []) + deprecated + pack_items
    created = open_cards_for(items, card_creator=card_creator)
    prune = catalog_prune_candidates()
    cycle_report: dict[str, Any] = {"ok": True, "skipped": True, "reason": "not_run"}
    try:
        from distr.core.harness.cycle import run_cycle

        cycle = run_cycle(base, nightly_report=nightly)
        cycle_report = {k: cycle.get(k) for k in (
            "ok", "accepted", "skipped", "reason", "cycle_id", "promoted", "rolled_back",
            "rollback_reason", "gates", "record_path")}
        if cycle.get("steps"):
            cycle_report["recursion"] = cycle["steps"].get("recursion")
            cycle_report["factory"] = cycle["steps"].get("factory")
    except Exception as exc:  # noqa: BLE001
        cycle_report = {"ok": False, "error": str(exc)[:160]}

    release_blocked = not bool(nightly.get("passed")) or not packs_ok
    report = {
        "suite": "continuous_ops",
        "generated_at": _now(),
        "date": date.today().isoformat(),
        "dry_run": False,
        "nightly": {
            "passed": bool(nightly.get("passed")),
            "thresholds": nightly.get("thresholds") or {},
            "behaviour": (nightly.get("behaviour") or {}).get("totals"),
            "skills_eval_failures": len((nightly.get("skills_eval") or {}).get("failures") or []),
            "efficiency": (nightly.get("behaviour") or {}).get("efficiency"),
        },
        "upstream_drift": {"checked": upstream.get("checked", 0),
                           "changed": upstream.get("changed", 0),
                           "removed": upstream.get("removed", 0),
                           "items": upstream.get("items") or []},
        "deprecated_hits": deprecated,
        "judgment_harvest": judgment,
        "packs": packs_report,
        "dhb": dhb_report,
        "cycle": cycle_report,
        "thresholds": {"nightly_passed": bool(nightly.get("passed")), "packs_ok": bool(packs_ok),
                       "dhb_reproducible": bool(dhb_report.get("reproducible"))
                       if dhb_report.get("available") else True},
        "cards_created": created,
        "prune_candidates": prune,
        "release_blocked": release_blocked,
    }
    if write_evidence:
        out_dir = base / "docs" / "release-evidence"
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / f"{date.today().isoformat()}-ops-nightly.json").write_text(
            json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
    return report


# ------------------------------------------------------------------ schedule (LaunchAgent)


def _schedule_paths(root: Path, home: Path | None = None) -> dict[str, Path]:
    base_home = Path(home) if home else Path.home()
    label = "com.decisionsai.nightly"
    return {
        "label": Path(label),
        "plist": base_home / "Library" / "LaunchAgents" / f"{label}.plist",
        "logs": root / "logs" / "nightly-ops.log",
        "err": root / "logs" / "nightly-ops.err.log",
    }


def schedule_plist(root: str | Path | None = None, *, hour: int = 3, minute: int = 0) -> dict[str, Any]:
    """Build the macOS LaunchAgent plist for the nightly ops script (no side effects)."""
    base = Path(root or PROJECT_ROOT).expanduser().resolve()
    paths = _schedule_paths(base)
    script = base / "scripts" / "continuous_ops.py"
    content = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{paths['label'].name}</string>
  <key>ProgramArguments</key>
  <array>
    <string>{sys.executable}</string>
    <string>{script}</string>
    <string>--run</string>
  </array>
  <key>WorkingDirectory</key><string>{base}</string>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key><integer>{int(hour)}</integer>
    <key>Minute</key><integer>{int(minute)}</integer>
  </dict>
  <key>StandardOutPath</key><string>{paths['logs']}</string>
  <key>StandardErrorPath</key><string>{paths['err']}</string>
</dict>
</plist>
"""
    return {
        "label": paths["label"].name,
        "plist_path": str(paths["plist"]),
        "content": content,
        "schedule": f"daily {int(hour):02d}:{int(minute):02d}",
        "install_command": f"launchctl load -w {paths['plist']}",
        "uninstall_command": f"launchctl unload -w {paths['plist']}",
    }


def schedule_weekly_cycle_plist(root: str | Path | None = None, *, hour: int = 4, minute: int = 0,
                               weekday: int = 0) -> dict[str, Any]:
    """Build the macOS LaunchAgent plist for the weekly closed-loop cycle (no side effects)."""
    base = Path(root or PROJECT_ROOT).expanduser().resolve()
    base_home = Path.home()
    label = "com.decisionsai.weekly-cycle"
    plist = base_home / "Library" / "LaunchAgents" / f"{label}.plist"
    script = base / "scripts" / "harness_flywheel.py"
    content = f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>{label}</string>
  <key>ProgramArguments</key>
  <array>
    <string>{sys.executable}</string>
    <string>{base / "scripts" / "continuous_ops.py"}</string>
    <string>--run</string>
  </array>
  <key>WorkingDirectory</key><string>{base}</string>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Weekday</key><integer>{int(weekday)}</integer>
    <key>Hour</key><integer>{int(hour)}</integer>
    <key>Minute</key><integer>{int(minute)}</integer>
  </dict>
  <key>StandardOutPath</key><string>{base / "logs" / "weekly-cycle.log"}</string>
  <key>StandardErrorPath</key><string>{base / "logs" / "weekly-cycle.err.log"}</string>
</dict>
</plist>
"""
    return {"label": label, "plist_path": str(plist), "content": content,
            "script": str(script), "schedule": f"weekly weekday={int(weekday)} {int(hour):02d}:{int(minute):02d}"}


def schedule_systemd_units(root: str | Path | None = None, *, hour: int = 3, minute: int = 0) -> dict[str, str]:
    """Linux systemd service/timer unit files for nightly ops + weekly cycle (content only)."""
    base = Path(root or PROJECT_ROOT).expanduser().resolve()
    service = f"""[Unit]
Description=DecisionsAI nightly ops + harness cycle
[Service]
Type=oneshot
WorkingDirectory={base}
ExecStart={sys.executable} {base / "scripts" / "continuous_ops.py"} --run
"""
    timer = f"""[Unit]
Description=DecisionsAI nightly ops timer
[Timer]
OnCalendar=*-*-* {int(hour):02d}:{int(minute):02d}:00
Persistent=true
[Install]
WantedBy=timers.target
"""
    weekly_timer = f"""[Unit]
Description=DecisionsAI weekly closed-loop cycle timer
[Timer]
OnCalendar=Sun *-*-* 04:00:00
Persistent=true
[Install]
WantedBy=timers.target
"""
    return {"decisionsai-ops.service": service, "decisionsai-ops.timer": timer,
            "decisionsai-cycle.timer": weekly_timer}


def install_schedule(
    root: str | Path | None = None,
    *,
    home: Path | None = None,
    hour: int = 3,
    minute: int = 0,
    write: bool = False,
    weekly_cycle: bool = True,
    systemd: bool = False,
) -> dict[str, Any]:
    """Return nightly (+weekly cycle) schedule specs; write files ONLY when ``write=True``."""
    base = Path(root or PROJECT_ROOT).expanduser().resolve()
    spec = schedule_plist(base, hour=hour, minute=minute)
    paths = _schedule_paths(base, home)
    plist_path = paths["plist"]
    spec["plist_path"] = str(plist_path)
    spec["install_command"] = f"launchctl load -w {plist_path}"
    spec["uninstall_command"] = f"launchctl unload -w {plist_path}"
    spec["installed"] = False
    weekly = schedule_weekly_cycle_plist(base)
    base_home = Path(home) if home else Path.home()
    weekly["plist_path"] = str(base_home / "Library" / "LaunchAgents" / f"{weekly['label']}.plist")
    weekly["installed"] = False
    spec["weekly_cycle"] = {k: weekly[k] for k in ("label", "plist_path", "schedule", "content", "installed")}
    if weekly_cycle:
        spec["weekly_cycle_path"] = weekly["plist_path"]
    units = schedule_systemd_units(base, hour=hour, minute=minute) if systemd else {}
    spec["systemd_units"] = {name: {"written_to": str(base / ".decisions" / "ops" / "systemd" / name)}
                             for name in units}
    spec["systemd_written"] = []
    if write:
        plist_path.parent.mkdir(parents=True, exist_ok=True)
        plist_path.write_text(spec["content"], encoding="utf-8")
        spec["installed"] = True
        if weekly_cycle:
            wpath = Path(weekly["plist_path"])
            wpath.parent.mkdir(parents=True, exist_ok=True)
            wpath.write_text(weekly["content"], encoding="utf-8")
            spec["weekly_cycle"]["installed"] = True
        if systemd:
            unit_dir = base / ".decisions" / "ops" / "systemd"
            unit_dir.mkdir(parents=True, exist_ok=True)
            for name, content in units.items():
                (unit_dir / name).write_text(content, encoding="utf-8")
                spec["systemd_written"].append(name)
    return spec


def ops_health(root: str | Path | None = None, *, home: Path | None = None) -> dict[str, Any]:
    """Read-only ops health: schedule presence, recent nightly evidence, cards, release gate."""
    base = Path(root or PROJECT_ROOT).expanduser().resolve()
    status = ops_status(base, home=home)
    checks = {
        "schedule_installed": bool((status.get("schedule") or {}).get("installed")),
        "nightly_evidence_present": bool(status.get("latest_nightly")),
        "release_not_blocked": not bool((status.get("latest_nightly") or {}).get("release_blocked")),
        "packs_verified": (status.get("packs") or {}).get("verified") == (status.get("packs") or {}).get("published")
        if (status.get("packs") or {}).get("published") else True,
        "open_cards": (status.get("cards") or {}).get("open", 0),
    }
    critical = [k for k in ("nightly_evidence_present", "release_not_blocked", "packs_verified")
                if not checks[k]]
    return {"ok": not critical, "checks": checks, "critical_failures": critical}


def ops_status(root: str | Path | None = None, *, home: Path | None = None) -> dict[str, Any]:
    """Read-only ops status: schedule presence, cards, latest evidence, latest nightly."""
    base = Path(root or PROJECT_ROOT).expanduser().resolve()
    paths = _schedule_paths(base, home)
    evidence_dir = base / "docs" / "release-evidence"
    nightly_files = sorted(evidence_dir.glob("*-ops-nightly.json")) if evidence_dir.is_dir() else []
    latest = None
    if nightly_files:
        try:
            payload = json.loads(nightly_files[-1].read_text(encoding="utf-8"))
            latest = {
                "file": str(nightly_files[-1]),
                "generated_at": payload.get("generated_at"),
                "nightly_passed": (payload.get("nightly") or {}).get("passed"),
                "release_blocked": payload.get("release_blocked"),
                "cards_created": len(payload.get("cards_created") or []),
                "upstream_changed": (payload.get("upstream_drift") or {}).get("changed"),
                "deprecated_hits": len(payload.get("deprecated_hits") or []),
            }
        except Exception:
            latest = None
    cards = list_ops_cards()
    judgment = {"records": None, "last_30d": None, "by_kind": {}}
    try:
        from datetime import timedelta

        from distr.core.judgment.corpus import corpus_stats, load_corpus

        stats = corpus_stats()
        cutoff = datetime.now(timezone.utc) - timedelta(days=30)
        recent = 0
        for row in load_corpus():
            try:
                created = datetime.fromisoformat(str(row.get("created_at") or "").replace("Z", "+00:00"))
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                if created >= cutoff:
                    recent += 1
            except ValueError:
                continue
        judgment = {"records": stats.get("records"), "last_30d": recent, "by_kind": stats.get("by_kind")}
    except Exception:
        pass
    packs = {"published": 0, "verified": 0}
    try:
        from distr.core.packs.pack import list_packs

        published = list_packs()
        packs = {"published": len(published), "verified": sum(1 for p in published if p.get("verified"))}
    except Exception:
        pass
    dhb_summary = {"available": False, "external_rows": 0}
    try:
        from distr.core.evals.dhb import latest_report

        report = latest_report()
        if report:
            dhb_summary = {"available": True, "ok": report.get("ok"),
                           "reproducible": (report.get("reproducibility") or {}).get("reproducible"),
                           "external_rows": report.get("external_rows", 0)}
    except Exception:
        pass
    return {
        "root": str(base),
        "schedule": {"label": paths["label"].name, "installed": paths["plist"].is_file(),
                     "plist_path": str(paths["plist"])},
        "cards": {"total": len(cards), "open": sum(1 for c in cards if c.get("status") == "todo")},
        "latest_nightly": latest,
        "judgment": judgment,
        "packs": packs,
        "dhb": dhb_summary,
        "health": {
            "schedule_installed": paths["plist"].is_file(),
            "nightly_evidence_present": latest is not None,
            "release_not_blocked": not bool((latest or {}).get("release_blocked")),
        },
    }
