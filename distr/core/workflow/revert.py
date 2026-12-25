"""Track-aware revert: undo exactly the commits of one card/track, then verify.

Tracks are recorded as ``{track_id, card_id, phase, task, commits, files, base_sha,
test_command}`` in ``<repo>/.decisions/tracks.jsonl``. ``revert_card`` supports:

  * ``safe`` — ``git revert --no-edit`` of the track's commits (newest first)
  * ``hard`` — ``git reset --hard <base_sha>``

After reverting it runs the recorded test command (or auto-detected pytest) and
restores the original HEAD if tests fail. Success records the card state as
``reverted`` and appends a hash-chained ``track_reverted`` receipt.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable


class RevertError(RuntimeError):
    """The revert could not be planned or safely executed."""


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _git(root: Path, *args: str, timeout: float = 60.0) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True,
                              timeout=timeout, check=False)
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except Exception as exc:  # noqa: BLE001
        return 1, "", str(exc)


def tracks_path(root: str | Path) -> Path:
    return Path(root) / ".decisions" / "tracks.jsonl"


def list_tracks(root: str | Path) -> list[dict[str, Any]]:
    path = tracks_path(root)
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _write_tracks(root: Path, rows: list[dict[str, Any]]) -> None:
    path = tracks_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, sort_keys=True, default=str) + "\n" for r in rows), encoding="utf-8")


def _find_track(root: Path, card_or_track: str) -> dict[str, Any] | None:
    needle = str(card_or_track or "").strip()
    for row in list_tracks(root):
        if str(row.get("track_id")) == needle or str(row.get("card_id")) == needle:
            return row
        if str(row.get("card_id")) == needle and needle:
            return row
    return None


def _commit_exists(root: Path, sha: str) -> bool:
    return _git(root, "cat-file", "-e", f"{sha}^{{commit}}")[0] == 0


def record_track(
    root: str | Path,
    track_id: str,
    *,
    card_id: str | None = None,
    phase: str = "implement",
    task: str = "",
    commits: Iterable[str] | None = None,
    files: Iterable[str] | None = None,
    base_sha: str | None = None,
    test_command: list[str] | str | None = None,
    receipt: bool = True,
) -> dict[str, Any]:
    """Record/update a track's commits so the card can be reverted as a unit."""
    repo = Path(root).expanduser().resolve()
    commit_list = [str(c).strip() for c in (commits or []) if str(c).strip()]
    for sha in commit_list:
        if not _commit_exists(repo, sha):
            raise RevertError(f"commit {sha!r} does not exist in {repo}")
    if base_sha is None and commit_list:
        rc, out, _ = _git(repo, "rev-parse", f"{commit_list[0]}^")
        if rc == 0 and out:
            base_sha = out.strip()
    if isinstance(test_command, str):
        test_command = test_command.split() if test_command.strip() else None
    existing = _find_track(repo, str(track_id))
    now = _now()
    record = {
        "track_id": str(track_id),
        "card_id": str(card_id) if card_id else str((existing or {}).get("card_id") or ""),
        "phase": str(phase or (existing or {}).get("phase") or "implement"),
        "task": str(task or (existing or {}).get("task") or ""),
        "commits": commit_list or list((existing or {}).get("commits") or []),
        "files": sorted({str(f) for f in (files or (existing or {}).get("files") or [])}),
        "base_sha": str(base_sha or (existing or {}).get("base_sha") or ""),
        "test_command": test_command if test_command is not None else (existing or {}).get("test_command"),
        "status": str((existing or {}).get("status") or "active"),
        "created_at": (existing or {}).get("created_at") or now,
        "updated_at": now,
    }
    rows = [r for r in list_tracks(repo) if str(r.get("track_id")) != record["track_id"]]
    rows.append(record)
    _write_tracks(repo, rows)
    receipt_id = ""
    if receipt:
        try:
            from distr.core.trust.receipts import append_receipt

            row = append_receipt("track_recorded", {
                "track_id": record["track_id"], "card_id": record["card_id"], "phase": record["phase"],
                "commits": record["commits"], "files": record["files"], "base_sha": record["base_sha"],
            })
            receipt_id = str((row or {}).get("receipt_id") or "")
        except Exception:
            receipt_id = ""
    record["receipt_id"] = receipt_id
    return record


def _resolve_test_command(root: Path, track: dict[str, Any], override: Any = None) -> list[str] | None:
    raw = override if override is not None else track.get("test_command")
    if isinstance(raw, str):
        return raw.split() if raw.strip() else None
    if isinstance(raw, (list, tuple)) and raw:
        return [str(x) for x in raw]
    if (root / "pytest.ini").is_file() or (root / "tests").is_dir():
        return [sys.executable, "-m", "pytest", "-q"]
    return None


def plan_revert(root: str | Path, card_or_track: str, *, strategy: str = "safe") -> dict[str, Any]:
    """Validate and describe the revert (no mutations). Wrong card / dirty tree fail closed."""
    repo = Path(root).expanduser().resolve()
    strategy = str(strategy or "safe").lower()
    if strategy not in {"safe", "hard"}:
        raise RevertError(f"unknown strategy {strategy!r}; use 'safe' or 'hard'")
    track = _find_track(repo, card_or_track)
    if track is None:
        raise RevertError(f"no track recorded for {card_or_track!r} — refusing to revert an unknown card")
    commits = [str(c) for c in (track.get("commits") or []) if str(c)]
    if not commits:
        raise RevertError(f"track {track.get('track_id')!r} has no commits to revert")
    for sha in commits:
        if not _commit_exists(repo, sha):
            raise RevertError(f"commit {sha!r} from track {track.get('track_id')!r} is missing")
        rc, _, _ = _git(repo, "merge-base", "--is-ancestor", sha, "HEAD")
        if rc != 0:
            raise RevertError(f"commit {sha!r} is not in the history of the current HEAD")
    rc, status, _ = _git(repo, "status", "--porcelain", "--untracked-files=no")
    if status:
        raise RevertError("working tree is not clean; commit or stash changes before reverting")
    _, head, _ = _git(repo, "rev-parse", "HEAD")
    base_sha = str(track.get("base_sha") or "")
    if strategy == "hard" and not base_sha:
        _, parent, _ = _git(repo, "rev-parse", f"{commits[0]}^")
        base_sha = parent.strip()
    if strategy == "hard" and not base_sha:
        raise RevertError("hard revert needs a base_sha (track has none and no parent commit)")
    safe_order = list(reversed(commits))
    return {
        "root": str(repo),
        "track_id": str(track.get("track_id")),
        "card_id": str(track.get("card_id") or ""),
        "strategy": strategy,
        "commits": safe_order if strategy == "safe" else commits,
        "base_sha": base_sha,
        "files": list(track.get("files") or []),
        "head_before": head.strip(),
        "test_command": _resolve_test_command(repo, track, None),
    }


def _record_card_state(root: Path, card_id: str, state: str, *, track_id: str = "") -> None:
    directory = root / ".decisions"
    directory.mkdir(parents=True, exist_ok=True)
    event = {"card_id": card_id, "state": state, "track_id": track_id, "at": _now()}
    with (directory / "card_states.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, sort_keys=True) + "\n")
    cards_file = directory / "kanban_cards.json"
    if cards_file.is_file():
        try:
            data = json.loads(cards_file.read_text(encoding="utf-8"))
            cards = data if isinstance(data, list) else data.get("cards") if isinstance(data, dict) else []
            changed = False
            for card in cards if isinstance(cards, list) else []:
                if isinstance(card, dict) and str(card.get("id") or card.get("card_id")) == str(card_id):
                    card["state"] = state
                    changed = True
            if changed:
                cards_file.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        except Exception:
            pass


def revert_card(
    root: str | Path,
    card_or_track: str,
    *,
    strategy: str = "safe",
    dry_run: bool = False,
    test_command: Any = None,
    rollback_on_test_failure: bool = True,
    record: bool = True,
) -> dict[str, Any]:
    """Revert one card's track (safe git revert or hard reset), test, and write a receipt."""
    repo = Path(root).expanduser().resolve()
    plan = plan_revert(repo, card_or_track, strategy=strategy)
    if test_command is not None:
        plan["test_command"] = _resolve_test_command(repo, {"test_command": test_command}, test_command)
    if dry_run:
        return {"dry_run": True, "ok": True, **plan}

    head_before = plan["head_before"]
    started = time.perf_counter()
    revert_failed = ""
    if plan["strategy"] == "safe":
        for sha in plan["commits"]:
            rc, out, err = _git(repo, "revert", "--no-edit", sha, timeout=90)
            if rc != 0:
                _git(repo, "revert", "--abort")
                revert_failed = f"git revert {sha[:10]} failed: {(err or out)[:200]}"
                break
    else:
        rc, out, err = _git(repo, "reset", "--hard", plan["base_sha"], timeout=90)
        if rc != 0:
            revert_failed = f"git reset --hard failed: {(err or out)[:200]}"

    _, head_after, _ = _git(repo, "rev-parse", "HEAD")
    tests: dict[str, Any] = {"ran": False, "passed": None, "summary": ""}
    restored = False
    ok = not revert_failed
    if ok and plan["test_command"]:
        cmd = [str(c) for c in plan["test_command"]]
        try:
            proc = subprocess.run(cmd, cwd=str(repo), capture_output=True, text=True, timeout=300, check=False)
            output = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
            summary_lines = [line.strip() for line in output.splitlines() if line.strip()]
            tests = {"ran": True, "passed": proc.returncode == 0, "summary": summary_lines[-1] if summary_lines else "",
                     "command": cmd}
            ok = proc.returncode == 0
        except Exception as exc:  # noqa: BLE001
            tests = {"ran": True, "passed": False, "summary": f"test command error: {exc}", "command": cmd}
            ok = False
        if not ok and rollback_on_test_failure:
            _git(repo, "reset", "--hard", head_before)
            restored = True
            _, head_after, _ = _git(repo, "rev-parse", "HEAD")

    receipt_id = ""
    card_state = ""
    if record:
        try:
            from distr.core.trust.receipts import append_receipt

            event = "track_reverted" if ok else "track_revert_failed"
            row = append_receipt(event, {
                "track_id": plan["track_id"], "card_id": plan["card_id"], "strategy": plan["strategy"],
                "commits": plan["commits"], "base_sha": plan["base_sha"], "head_before": head_before,
                "head_after": head_after.strip(), "tests": tests, "ok": ok,
                "revert_failed": revert_failed, "restored_after_test_failure": restored,
                "files": plan["files"],
            })
            receipt_id = str((row or {}).get("receipt_id") or "")
        except Exception:
            receipt_id = ""

    if ok and plan["card_id"]:
        _record_card_state(repo, plan["card_id"], "reverted", track_id=plan["track_id"])
        card_state = "reverted"
        if record:
            rows = list_tracks(repo)
            for row in rows:
                if str(row.get("track_id")) == plan["track_id"]:
                    row["status"] = "reverted"
                    row["reverted_at"] = _now()
                    row["revert_strategy"] = plan["strategy"]
            _write_tracks(repo, rows)

    return {
        "dry_run": False,
        "ok": ok,
        "track_id": plan["track_id"],
        "card_id": plan["card_id"],
        "strategy": plan["strategy"],
        "commits": plan["commits"],
        "base_sha": plan["base_sha"],
        "files": plan["files"],
        "head_before": head_before,
        "head_after": head_after.strip(),
        "tests": tests,
        "restored_after_test_failure": restored,
        "revert_failed": revert_failed,
        "card_state": card_state,
        "receipt_id": receipt_id,
        "duration_ms": round((time.perf_counter() - started) * 1000.0, 1),
    }
