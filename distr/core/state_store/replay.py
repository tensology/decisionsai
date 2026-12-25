"""Deterministic replay, timeline and diff for recorded runs."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .cas import get_bytes, materialise_manifest, tree_digest
from .handlers import REPLAY_HANDLERS
from .recorder import RunNotFound, load_run


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _sandbox_digest(sandbox: Path) -> str:
    files: dict[str, dict[str, Any]] = {}
    for path in sorted(sandbox.rglob("*"), key=lambda p: p.as_posix()):
        if not path.is_file():
            continue
        rel = path.relative_to(sandbox).as_posix()
        files[rel] = {"sha": hashlib.sha256(path.read_bytes()).hexdigest()}
    return tree_digest(files)


def _apply_file_change(sandbox: Path, event: dict[str, Any]) -> bool:
    rel = str(event.get("path") or "")
    if not rel:
        return False
    target = sandbox / rel
    after_sha = event.get("after_sha")
    if after_sha is None:
        if target.is_file():
            target.unlink()
            return True
        return False
    data = get_bytes(str(after_sha))
    if data is None:
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return True


def _run_cmd(command: list[str], cwd: Path, timeout: float = 120.0) -> tuple[int, str]:
    try:
        proc = subprocess.run([str(c) for c in command], cwd=str(cwd), capture_output=True, text=True,
                              timeout=timeout, check=False)
        return int(proc.returncode), ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    except Exception as exc:  # noqa: BLE001
        return 1, f"command error: {exc}"


def replay_run(
    run_id: str,
    *,
    sandbox_dir: str | Path | None = None,
    execute_tools: bool = True,
    execute_verify: bool = True,
    mutate_files: dict[str, str | None] | None = None,
    keep_sandbox: bool = False,
) -> dict[str, Any]:
    """Replay a recorded run in a sandbox: same tool sequence, reconstructed artifacts, verify."""
    run = load_run(run_id)
    events: list[dict[str, Any]] = list(run.get("events_list") or [])
    temp_created = sandbox_dir is None
    sandbox = Path(sandbox_dir) if sandbox_dir else Path(tempfile.mkdtemp(prefix=f"replay-{run_id}-"))
    sandbox.mkdir(parents=True, exist_ok=True)

    start_manifest = run.get("start_manifest") or {}
    start_replay = materialise_manifest(start_manifest, sandbox)
    recorded_start = str(run.get("start_tree_digest") or start_manifest.get("tree_digest") or "")
    start_snapshot_match = bool(start_replay["tree_digest"] == recorded_start and not start_replay["missing"])

    recorded_sequence = [(str(e.get("name")), str(e.get("args_digest"))) for e in events if e.get("type") == "tool_call"]
    walked_sequence: list[tuple[str, str]] = []
    live_total = 0
    live_matched = 0
    live_details: list[dict[str, Any]] = []
    scripted = 0
    verify_events: list[dict[str, Any]] = []
    apply_errors: list[str] = []
    for event in events:
        kind = event.get("type")
        if kind == "tool_call":
            walked_sequence.append((str(event.get("name")), str(event.get("args_digest"))))
            handler = REPLAY_HANDLERS.get(str(event.get("name")))
            if execute_tools and handler is not None:
                live_total += 1
                raw_args = get_bytes(str(event.get("args_ref") or ""))
                try:
                    args = json.loads(raw_args.decode("utf-8")) if raw_args else {}
                except Exception:
                    args = {}
                try:
                    result = handler(args if isinstance(args, dict) else {}, sandbox)
                    digest = _sha(_canonical(result))
                    matched = digest == str(event.get("result_digest"))
                except Exception as exc:  # noqa: BLE001
                    digest, matched = "", False
                    result = {"error": type(exc).__name__}
                    live_details.append({"tool": event.get("name"), "error": str(exc)[:120]})
                if matched:
                    live_matched += 1
                else:
                    live_details.append({"tool": event.get("name"), "expected": event.get("result_digest"),
                                         "got": digest})
            else:
                scripted += 1
        elif kind == "file_change":
            if not _apply_file_change(sandbox, event):
                apply_errors.append(str(event.get("path")))
        elif kind == "verify":
            verify_events.append(event)

    mutations: list[str] = []
    for rel, content in (mutate_files or {}).items():
        target = sandbox / rel
        if content is None:
            if target.is_file():
                target.unlink()
            mutations.append(rel)
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(content), encoding="utf-8")
            mutations.append(rel)

    final_digest = _sandbox_digest(sandbox)
    recorded_end = str(run.get("end_tree_digest") or "")
    artifact_hash_equal = bool(final_digest == recorded_end and not mutations)
    artifact_fidelity = 1.0 if artifact_hash_equal else 0.0

    verify_results: list[dict[str, Any]] = []
    regression_detected = False
    verify_fidelity = 1.0
    if execute_verify:
        for event in verify_events:
            cmd = [str(c) for c in (event.get("command") or [])]
            rc, output = _run_cmd(cmd, sandbox)
            passed = rc == 0
            recorded_passed = bool(event.get("passed"))
            matches = passed == recorded_passed
            if recorded_passed and not passed:
                regression_detected = True
            if not matches:
                verify_fidelity = 0.0
            verify_results.append({"command": cmd, "passed": passed, "recorded_passed": recorded_passed,
                                   "matches_recorded": matches, "exit_code": rc,
                                   "output_sha": _sha(output)[:16]})
    if mutations and not verify_events:
        regression_detected = not artifact_hash_equal

    sequence_match = recorded_sequence == walked_sequence
    sequence_fidelity = 1.0 if sequence_match else (
        sum(1 for a, b in zip(recorded_sequence, walked_sequence) if a == b) / max(1, len(recorded_sequence)))
    live_fidelity = round(live_matched / live_total, 4) if live_total else 1.0
    start_fidelity = 1.0 if start_snapshot_match else 0.0
    components = [start_fidelity, sequence_fidelity, artifact_fidelity, live_fidelity, verify_fidelity]
    fidelity = round(sum(components) / len(components), 4)

    result = {
        "run_id": run_id,
        "kind": run.get("kind"),
        "status": run.get("status"),
        "events": len(events),
        "tool_calls": len(recorded_sequence),
        "tool_sequence_match": bool(sequence_match),
        "sequence_fidelity": round(sequence_fidelity, 4),
        "start_snapshot_match": bool(start_snapshot_match),
        "start_files_materialised": start_replay["files"],
        "start_missing": start_replay["missing"],
        "artifact_hash_equal": bool(artifact_hash_equal),
        "artifact_fidelity": artifact_fidelity,
        "final_tree_digest": final_digest,
        "recorded_end_tree_digest": recorded_end,
        "live_tools": {"replayed": live_total, "matched": live_matched, "scripted": scripted,
                       "fidelity": live_fidelity, "details": live_details},
        "verify": {"ran": bool(execute_verify and verify_events), "results": verify_results},
        "verify_fidelity": verify_fidelity,
        "mutations": mutations,
        "regression_detected": bool(regression_detected),
        "apply_errors": apply_errors,
        "fidelity": fidelity,
        "sandbox": str(sandbox),
    }
    if temp_created and not keep_sandbox:
        shutil.rmtree(sandbox, ignore_errors=True)
        result["sandbox"] = ""
    return result


def run_timeline(run_id: str) -> dict[str, Any]:
    """Chronological, scrubbable view of a run's events and snapshots."""
    run = load_run(run_id)
    entries: list[dict[str, Any]] = []
    for event in run.get("events_list") or []:
        kind = event.get("type")
        if kind == "tool_call":
            summary = f"{event.get('name')} ok={event.get('ok')} result={str(event.get('result_digest'))[:8]}"
        elif kind == "file_change":
            after = str(event.get("after_sha") or "deleted")
            summary = f"file {event.get('path')} after={after[:8]}"
        elif kind == "verify":
            summary = f"verify {' '.join(event.get('command') or [])} passed={event.get('passed')}"
        else:
            summary = str(kind)
        entries.append({"seq": event.get("seq"), "ts": event.get("ts"), "type": kind, "summary": summary})
    return {
        "run_id": run_id,
        "kind": run.get("kind"),
        "status": run.get("status"),
        "started_at": run.get("started_at"),
        "finished_at": run.get("finished_at"),
        "entries": entries,
        "snapshots": {
            "start_tree_digest": run.get("start_tree_digest"),
            "end_tree_digest": run.get("end_tree_digest"),
            "start_files": len((run.get("start_manifest") or {}).get("files") or {}),
            "end_files": len((run.get("end_manifest") or {}).get("files") or {}),
        },
    }


def run_diff(run_id: str) -> dict[str, Any]:
    """Diff the start and end snapshots of a run (file-level added/changed/removed)."""
    run = load_run(run_id)
    start = {rel: meta for rel, meta in ((run.get("start_manifest") or {}).get("files") or {}).items()}
    end = {rel: meta for rel, meta in ((run.get("end_manifest") or {}).get("files") or {}).items()}
    added = sorted(set(end) - set(start))
    removed = sorted(set(start) - set(end))
    changed = sorted(rel for rel in set(start) & set(end) if str(start[rel].get("sha")) != str(end[rel].get("sha")))
    return {
        "run_id": run_id,
        "start_tree_digest": run.get("start_tree_digest"),
        "end_tree_digest": run.get("end_tree_digest"),
        "added": added,
        "removed": removed,
        "changed": changed,
        "unchanged": len(set(start) & set(end)) - len(changed),
        "added_detail": {rel: end[rel].get("sha") for rel in added},
        "removed_detail": {rel: start[rel].get("sha") for rel in removed},
        "changed_detail": {rel: {"before": start[rel].get("sha"), "after": end[rel].get("sha")} for rel in changed},
    }
