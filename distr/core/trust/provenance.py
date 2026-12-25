"""Real git provenance, recon hit-rate, rework and cost capture for Trust Receipts."""
from __future__ import annotations

import hashlib
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


def _now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _run_git(root: Path, args: list[str], *, timeout: float = 8.0, strip: bool = True) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True, text=True, timeout=timeout, check=False,
        )
        stdout = (proc.stdout or "") if not strip else (proc.stdout or "").strip()
        return proc.returncode, stdout, (proc.stderr or "").strip()
    except Exception as exc:
        return 1, "", str(exc)


def _hash_file(path: Path) -> str:
    try:
        if not path.is_file():
            return ""
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(65536), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return ""


def _parse_status(text: str) -> dict[str, str]:
    entries: dict[str, str] = {}
    for line in str(text or "").splitlines():
        if len(line) < 4:
            continue
        code = line[:2]
        path = line[3:].strip()
        if " -> " in path:
            path = path.split(" -> ")[-1].strip()
        if path.startswith('"') and path.endswith('"'):
            path = path[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        if path:
            entries[path] = code.strip() or code
    return entries


def capture_repo_state(project_root: str | Path) -> dict[str, Any]:
    """Capture branch/HEAD/status/diff paths and content hashes for changed files."""
    root = Path(project_root).expanduser().resolve() if str(project_root or "").strip() else Path(".")
    state: dict[str, Any] = {
        "schema": 1,
        "captured_at": _now_iso(),
        "project_root": str(root),
        "is_git_repo": False,
        "head": "",
        "branch": "",
        "upstream": "",
        "dirty_paths": [],
        "status": {},
        "changed_paths": [],
        "file_hashes": {},
    }
    if not root.is_dir():
        return state
    rc, inside, _ = _run_git(root, ["rev-parse", "--is-inside-work-tree"])
    if rc != 0 or inside.lower() != "true":
        return state
    state["is_git_repo"] = True
    _, head, _ = _run_git(root, ["rev-parse", "HEAD"])
    _, branch, _ = _run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"])
    rc_up, upstream, _ = _run_git(root, ["rev-parse", "@{u}"])
    _, porcelain, _ = _run_git(root, ["status", "--porcelain"], strip=False)
    status = _parse_status(porcelain)
    diff_paths: set[str] = set()
    rc_diff, diff_out, _ = _run_git(root, ["diff", "--name-only", "HEAD"])
    if rc_diff == 0 and diff_out:
        diff_paths.update(line.strip().strip('"') for line in diff_out.splitlines() if line.strip())
    changed = set(status) | diff_paths
    hashes = {path: _hash_file(root / path) for path in sorted(changed) if (root / path).is_file()}
    state.update({
        "head": head,
        "branch": branch,
        "upstream": upstream if rc_up == 0 else "",
        "dirty_paths": sorted(status),
        "status": status,
        "changed_paths": sorted(changed),
        "file_hashes": hashes,
    })
    return state


def diff_since(project_root: str | Path, before: dict[str, Any] | None, *, after: dict[str, Any] | None = None) -> dict[str, Any]:
    """Compute actual changed paths/hashes between two captured repo states."""
    root = Path(project_root).expanduser().resolve() if str(project_root or "").strip() else Path(".")
    before = before if isinstance(before, dict) else {}
    after = after if isinstance(after, dict) else capture_repo_state(root)
    result: dict[str, Any] = {
        "schema": 1,
        "captured_at": _now_iso(),
        "project_root": str(root),
        "is_git_repo": bool(after.get("is_git_repo")),
        "head_before": str(before.get("head") or ""),
        "head_after": str(after.get("head") or ""),
        "branch_before": str(before.get("branch") or ""),
        "branch_after": str(after.get("branch") or ""),
        "dirty_before": list(before.get("dirty_paths") or []),
        "dirty_after": list(after.get("dirty_paths") or []),
        "committed_paths": [],
        "changed_paths": [],
        "file_hashes": {},
    }
    if not after.get("is_git_repo"):
        return result
    changed: set[str] = set()
    committed: set[str] = set()
    head_before = str(before.get("head") or "")
    head_after = str(after.get("head") or "")
    if head_before and head_after and head_before != head_after:
        rc, out, _ = _run_git(root, ["diff", "--name-only", head_before, head_after])
        if rc == 0 and out:
            committed = {line.strip().strip('"') for line in out.splitlines() if line.strip()}
            changed.update(committed)
    before_changed = set(before.get("changed_paths") or [])
    before_hashes = dict(before.get("file_hashes") or {})
    after_hashes = dict(after.get("file_hashes") or {})
    for path in after.get("changed_paths") or []:
        old = before_hashes.get(path)
        new = after_hashes.get(path)
        if path in before_changed and old == new:
            continue
        changed.add(path)
    for path, old in before_hashes.items():
        if path in changed:
            continue
        current = _hash_file(root / path)
        if current != old:
            changed.add(path)
    paths = sorted(changed)
    result["committed_paths"] = sorted(committed)
    result["changed_paths"] = paths
    result["file_hashes"] = {path: _hash_file(root / path) for path in paths}
    return result


def _normalize_path(value: Any) -> str:
    text = str(value or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    return text.rstrip("/") or "."


def recon_hit(work_item: dict[str, Any], changed_paths: Iterable[Any] | None) -> dict[str, Any]:
    """Compare recon predicted affected files against actual changed paths."""
    work_item = work_item if isinstance(work_item, dict) else {}
    recon = work_item.get("recon") if isinstance(work_item.get("recon"), dict) else {}
    predicted_raw = recon.get("affected_files") if isinstance(recon.get("affected_files"), list) else []
    if not predicted_raw:
        predicted_raw = work_item.get("affected_surfaces") if isinstance(work_item.get("affected_surfaces"), list) else []
    predicted = [_normalize_path(item) for item in predicted_raw if str(item or "").strip()]
    actual = [_normalize_path(item) for item in (changed_paths or []) if str(item or "").strip()]
    hits: list[str] = []
    for pred in predicted:
        for path in actual:
            if path == pred or path.startswith(pred + "/") or pred.startswith(path + "/"):
                if pred not in hits:
                    hits.append(pred)
                break
    hit_rate = round(len(hits) / len(predicted), 4) if predicted else None
    return {
        "predicted": predicted,
        "actual": actual,
        "hits": hits,
        "hit_rate": hit_rate,
        "hit": bool(hits) if predicted else None,
    }


def record_recon_hit(work_item: dict[str, Any], changed_paths: Iterable[Any] | None) -> dict[str, Any]:
    result = recon_hit(work_item, changed_paths)
    if isinstance(work_item, dict):
        work_item["recon_hit"] = result
        work_item["actual_changed_paths"] = list(result.get("actual") or [])
    try:
        from distr.core.workflow.queue_metrics import record_event

        fields = {
            "work_item_id": work_item.get("id") if isinstance(work_item, dict) else None,
            "predicted": len(result["predicted"]),
            "actual": len(result["actual"]),
            "hits": len(result["hits"]),
            "hit_rate": result["hit_rate"],
        }
        if result.get("hit") is not None:
            fields["hit"] = result["hit"]
        record_event("recon_hit_evaluated", **fields)
    except Exception:
        pass
    return result


def record_rework(work_item: dict[str, Any], *, trigger: str, reason: str = "", chunk_id: str = "") -> int:
    """Increment rework_count and append a bounded trigger history entry."""
    if not isinstance(work_item, dict):
        return 0
    count = int(work_item.get("rework_count") or 0) + 1
    work_item["rework_count"] = count
    history = work_item.setdefault("rework_history", [])
    if isinstance(history, list):
        history.append({
            "at": _now_iso(),
            "trigger": str(trigger or "unknown")[:120],
            "reason": str(reason or "")[:500],
            "chunk_id": str(chunk_id or ""),
        })
        del history[:-20]
    try:
        from distr.core.workflow.queue_metrics import record_event

        record_event(
            "rework_recorded",
            work_item_id=work_item.get("id"),
            chunk_id=str(chunk_id or ""),
            trigger=str(trigger or "unknown"),
            rework_count=count,
        )
    except Exception:
        pass
    return count


def cost_snapshot(
    *,
    run_id: int | None = None,
    project_id: int | None = None,
    client_key: str | None = None,
    limit: int = 250,
) -> dict[str, Any]:
    """Read real spend/tokens from the durable cost ledger (never estimates locally)."""
    empty = {
        "available": False,
        "entries": 0,
        "cost_usd": 0.0,
        "provider_cost_usd": 0.0,
        "resource_cost_usd": 0.0,
        "tokens_total": 0,
    }
    try:
        from distr.core.cost_ledger.service import list_entries

        data = list_entries(
            limit=limit, run_id=run_id, project_id=project_id,
            client_key=client_key, display="explicit",
        )
        items = data.get("items") or []
        if not isinstance(items, list):
            return empty
        return {
            "available": True,
            "entries": len(items),
            "cost_usd": round(sum(float(row.get("cost_usd") or 0.0) for row in items if isinstance(row, dict)), 6),
            "provider_cost_usd": round(sum(float(row.get("provider_cost_usd") or 0.0) for row in items if isinstance(row, dict)), 6),
            "resource_cost_usd": round(sum(float(row.get("resource_cost_usd") or 0.0) for row in items if isinstance(row, dict)), 6),
            "tokens_total": sum(int(row.get("tokens_total") or 0) for row in items if isinstance(row, dict)),
        }
    except Exception:
        return empty


# ------------------------------------------------------------------ policy seal


def record_policy_digest(state: dict) -> dict:
    """Persist the compiled policy digest + signature in the trust store."""
    import json

    from .policy_engine import integrity_state_path

    path = integrity_state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    except OSError:
        pass
    return dict(state or {})


def policy_digest_snapshot() -> dict | None:
    """Read the recorded policy seal (digest + signature + sealed files)."""
    from .policy_engine import load_integrity_state

    return load_integrity_state()
