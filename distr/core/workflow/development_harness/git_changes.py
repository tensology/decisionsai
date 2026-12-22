"""Development harness module: git_changes."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
import hashlib
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import subprocess
import threading
import time
from types import SimpleNamespace
from typing import Any
import uuid

from distr.core.chat import ChatService, _append_user_turn, _chat_params, record_chat_audit_event
from distr.core.db import Chat, get_session
from distr.core.db.projects import Project
from distr.core.db.time import utc_now_naive
from distr.core.workflow.development_threads import (
    development_board,
    development_scope_identity,
    development_thread_metadata,
)

from ._runtime import dh as _dh

logger = logging.getLogger("distr.core.workflow.development_harness")

from .local_workers import (
    ACTIVE_EXECUTION_STATUSES,
    CLI_BACKENDS,
    LEGACY_LOCAL_WORKER_ALIASES,
    LOCAL_HARNESS_PRESETS,
    LOCAL_OLLAMA_LABEL_HINTS,
    LOCAL_OLLAMA_WORKER_PREFIX,
    _FOLLOWUP_STARTUP_PROCESS,
    _LOCAL_MODEL_PROVIDERS,
    _NATIVE_STALE_GRACE_SECONDS,
    _NATIVE_STALE_SEEN,
    _PROCESS_STARTED_AT,
    _is_excluded_local_worker_model,
    _ollama_reachable_installed_ids,
    _unload_ollama_model,
    available_local_harness_presets,
    available_local_harness_workers,
    hosted_cli_model_or_auto,
    local_harness_model_is_available,
    local_harness_preset_is_available,
    local_ollama_worker_id,
    local_ollama_worker_label,
    parse_local_ollama_worker,
    resolve_local_harness_selection,
)

_MAX_FINGERPRINT_BYTES = 10 * 1024 * 1024
_MAX_FINGERPRINT_FILES = 500
_NOOP_PHRASE_RE = re.compile(
    r"\b(?:no\s+changes?\s+(?:needed|required)|nothing\s+to\s+(?:change|update|modify|do)|"
    r"already\s+(?:implemented|fixed|present|up\s+to\s+date|in\s+place|resolved))\b",
    re.IGNORECASE,
)


def _output_justifies_noop(output: str, *, step_contract: dict[str, Any] | None = None) -> bool:
    if isinstance(step_contract, dict):
        if step_contract.get("allow_noop") is False:
            return False
        if step_contract.get("requires_file_change") and not step_contract.get("allow_noop"):
            return False
    lowered = str(output or "").strip()
    return bool(_NOOP_PHRASE_RE.search(lowered))


def _turn_outcome(
    *,
    backend_id: str,
    runtime_id: str,
    success: bool,
    result: Any,
    changes: dict[str, Any],
    summary: str,
    noop: bool = False,
) -> dict[str, Any]:
    evidence = result.evidence if isinstance(getattr(result, "evidence", None), dict) else {}
    tool_counts = evidence.get("tool_counts") if isinstance(evidence.get("tool_counts"), dict) else {}
    files = changes.get("files") if isinstance(changes.get("files"), list) else []
    payload = {
        "backend_id": str(backend_id or ""),
        "runtime_id": str(runtime_id or ""),
        "success": bool(success),
        "tool_counts": tool_counts,
        "git_change_count": len(files),
        "summary": str(summary or "")[:2000],
    }
    if noop:
        payload["noop"] = True
    return payload


_RUN_CONTINUITY_PARAGRAPH = re.compile(r"(?:^|\n)[ \t]*run continuity:.*?(?=\n[ \t]*\n|\Z)", re.IGNORECASE | re.DOTALL)


def _prompt_expects_project_change(prompt: str, *, autonomy_level: str) -> bool:
    """Conservatively identify direct implementation requests.

    This is a runtime completion guard, not an intent router. It prevents an
    agent from treating an offer to do the work as successful completion.
    """
    if str(autonomy_level or "").strip().lower() == "plan":
        return False
    # 2026-11-12 storefront-1114: automation boilerplate ("Run continuity: read and update
    # the retained Decisions automation memory ...") names bookkeeping outside the
    # project, not project work. Its "update" made every scheduled run change-expected,
    # so a clean run with no recorded test receipt was blocked as "Verification incomplete".
    from distr.core.turn_runtime.verification import verification_instruction

    task = _RUN_CONTINUITY_PARAGRAPH.sub("\n\n", verification_instruction(prompt))
    clean = re.sub(r"\s+", " ", task).strip().lower()
    if not clean or _audit_only_request(clean):
        return False
    if re.match(r"^(?:what|why|how|where|when|who|explain|describe|tell me)\b", clean):
        return False
    # 2026-11-12 fluid1: "without editing any files, ..." is a question, not an implementation request.
    if re.search(r"\b(?:without|no)\s+(?:editing|changing|modifying|touching)\b", clean):
        return False
    # Scheduled catalog/pipeline jobs write data and do cleanup; that is not a
    # project-code change unless the user asked to change the implementation.
    if re.search(r"\b(?:catalog pipeline|on every run|scheduled (?:task|run|job))\b", clean) and not re.search(
        r"\b(?:fix|implement|refactor|edit|change the (?:code|implementation|script|pipeline))\b", clean
    ):
        return False
    return bool(
        re.search(
            r"\b(?:add|build|change|create|delete|edit|fix|give\s+(?:this|the|my)\b|implement|make|move|refactor|remove|rename|replace|set|update|write)\b",
            clean,
        )
    )


def _audit_only_request(prompt: str, *, bounded_automation: str | None = None) -> bool:
    """Scope the current instruction, never an old request in source/history."""
    if str(bounded_automation or "").strip():
        return False
    text = re.sub(r"\s+", " ", str(prompt or "").split('\n\nRetained proposal conversation evidence', 1)[0]).strip().lower()
    if re.search(r'\b(?:audit[ -]only|review[ -]only|strictly read[ -]only)\b', text):
        return True
    # Operational work that starts with "Review" but then files tickets or takes
    # action is not an audit-only / plan-locked turn.
    if re.search(
        r"\b(?:create|file|open|raise)\s+tickets?\b|\btriage\s+and\s+ticket\b",
        text,
    ):
        return False
    if re.match(
        r"^(?:(?:please|can you|could you|ok)[, ]+)*"
        r"(?:fix|implement|build|add|change|deploy|update|edit|remove|replace|correct|revise|"
        r"carry out [^.!?]{0,100}\bcorrections)\b",
        text,
    ):
        return False
    from distr.core.intent_scope import requests_read_only_run

    # "keep production read-only" in a steer limits production, not this turn.
    if requests_read_only_run(text) or re.search(
        r"\b(?:do not|don't) (?:make fixes|(?:edit|modify|change) (?:[\w-]+ ){0,2}?(?:files?|code|anything)\b)", text
    ):
        return True
    if re.search(r"\b(?:and|then)\s+(?:fix|implement|change|deploy|publish)\b", text):
        return False
    return bool(re.match(r"^(?:(?:please|can you|could you|ok)[, ]+)*(?:audit|review|inspect|assess|check whether|check if)\b", text))


def _git_project_root(folder: str) -> Path | None:
    path = Path(str(folder or "")).expanduser()
    if not path.is_dir():
        return None
    result = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    if result.returncode:
        return None
    root = Path(result.stdout.strip()).resolve()
    return root if root.is_dir() else None


def _git_status_snapshot(folder: str) -> dict[str, str]:
    root = _git_project_root(folder)
    if root is None:
        return {}
    result = subprocess.run(
        ["git", "-C", str(root), "status", "--porcelain=v1", "--untracked-files=all"],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    if result.returncode:
        return {}
    snapshot: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if len(line) < 4:
            continue
        status, path = line[:2], line[3:].strip()
        if " -> " in path:
            path = path.rsplit(" -> ", 1)[-1]
        path = path.strip('"')
        if path:
            snapshot[path] = status
    return snapshot


def _git_untracked_fingerprints(folder: str, status: dict[str, str] | None = None) -> dict[str, str]:
    """Fingerprint untracked files so mid-run edits stay visible.

    Git porcelain keeps ``??`` after content changes. Status-only baselines
    therefore hide edits to files that were already untracked when the turn
    started. Content hashes close that gap for the harness change counter.
    """
    root = _git_project_root(folder)
    if root is None:
        return {}
    snapshot = status if status is not None else _dh()._git_status_snapshot(str(root))
    fingerprints: dict[str, str] = {}
    for relative, entry_status in snapshot.items():
        if len(fingerprints) >= _MAX_FINGERPRINT_FILES:
            break
        if entry_status != "??":
            continue
        candidate = (root / relative).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            continue
        if candidate.is_file():
            fingerprints[relative] = _file_fingerprint(candidate)
    return fingerprints


def _git_dirty_fingerprints(folder: str, status: dict[str, str]) -> dict[str, str]:
    root = _git_project_root(folder)
    if root is None:
        return {}
    fingerprints = {}
    for relative in status:
        if len(fingerprints) >= _MAX_FINGERPRINT_FILES:
            break
        candidate = (root / relative).resolve()
        if candidate.is_relative_to(root):
            fingerprints[relative] = _file_fingerprint(candidate)
    return fingerprints


def _git_head(folder: str) -> str:
    result = subprocess.run(['git', '-C', folder, 'rev-parse', '--verify', 'HEAD'],
                            capture_output=True, text=True, check=False, timeout=10)
    return result.stdout.strip() if result.returncode == 0 else ''


def _file_fingerprint(path: Path, *, max_bytes: int = _MAX_FINGERPRINT_BYTES) -> str:
    if not path.exists():
        return "missing"
    if not path.is_file():
        return "unsupported"
    try:
        st = path.stat()
    except OSError:
        return "missing"
    if st.st_size > max_bytes:
        return f"skipped_large:{st.st_size}:{st.st_mtime_ns}"
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _batch_numstat(root: Path, base_ref: str) -> dict[str, tuple[int, int]]:
    """Collect per-file additions/deletions in one git subprocess instead of one per file."""
    result = subprocess.run(
        ["git", "-C", str(root), "diff", "--numstat", base_ref],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    stats: dict[str, tuple[int, int]] = {}
    if result.returncode != 0 or not result.stdout:
        return stats
    for line in result.stdout.splitlines():
        columns = line.split("\t", 2)
        if len(columns) < 3:
            continue
        add = int(columns[0]) if columns[0].isdigit() else 0
        delete = int(columns[1]) if columns[1].isdigit() else 0
        rel = columns[2].strip().strip('"')
        if rel:
            stats[rel] = (add, delete)
    return stats


def _turn_change_manifest(
    folder: str,
    before: dict[str, str],
    *,
    before_untracked: dict[str, str] | None = None,
    before_fingerprints: dict[str, str] | None = None,
    before_head: str = '',
) -> dict[str, Any]:
    root = _git_project_root(folder)
    if root is None:
        return {"files": [], "additions": 0, "deletions": 0, "reversible": False}
    after = _dh()._git_status_snapshot(str(root))
    committed = set()
    if before_head and before_head != _dh()._git_head(str(root)):
        result = subprocess.run(['git', '-C', str(root), 'diff', '--name-only', '-z', before_head, 'HEAD'],
                                capture_output=True, text=True, check=True, timeout=20)
        committed.update(filter(None, result.stdout.split('\0')))
    before_fps = {
        str(path): str(digest)
        for path, digest in dict(before_untracked or {}).items()
        if path and digest
    }
    after_fps = _git_untracked_fingerprints(str(root), after)

    def content_changed(path: str) -> bool:
        previous = (before_fingerprints or {}).get(path)
        candidate = (root / path).resolve()
        return bool(previous and candidate.is_relative_to(root) and previous != _file_fingerprint(candidate))

    def _untracked_content_changed(path: str) -> bool:
        return (
            before.get(path) == "??"
            and after.get(path) == "??"
            and bool(before_fps.get(path))
            and before_fps.get(path) != after_fps.get(path)
        )

    paths = sorted(
        path
        for path in set(before) | set(after) | committed
        if path in committed or before.get(path) != after.get(path) or _untracked_content_changed(path) or content_changed(path)
    )
    head_numstat = _batch_numstat(root, "HEAD") if paths else {}
    committed_numstat = _batch_numstat(root, before_head) if (paths and committed and before_head) else {}
    files: list[dict[str, Any]] = []
    total_additions = 0
    total_deletions = 0
    for relative in paths:
        candidate = (root / relative).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            continue
        status = after.get(relative) or ('committed' if relative in committed else " D" if not candidate.exists() else " M")
        additions = deletions = 0
        if status == "??" and candidate.is_file():
            try:
                if candidate.stat().st_size <= _MAX_FINGERPRINT_BYTES:
                    additions = len(candidate.read_text(encoding="utf-8", errors="replace").splitlines())
            except OSError:
                additions = 0
            # Content-only edits to an already-untracked file still need a
            # non-zero counter so Studio does not classify the turn as noop.
            if additions == 0 and _untracked_content_changed(relative):
                additions = 1
        else:
            stat_map = committed_numstat if relative in committed else head_numstat
            if relative in stat_map:
                additions, deletions = stat_map[relative]
        if relative in before and before_fingerprints:
            # HEAD includes the user's pre-existing edits. Do not present
            # those line totals as changes made by this turn.
            additions = deletions = 0
        total_additions += additions
        total_deletions += deletions
        files.append(
            {
                "path": relative,
                "status": status,
                "additions": additions,
                "deletions": deletions,
                "after_fingerprint": _file_fingerprint(candidate),
                "line_counts_available": not (relative in before and bool(before_fingerprints)),
                "reversible": relative not in committed and relative not in before and status in {"??", " M", "M ", "MM", " D", "D "},
            }
        )
    return {
        "files": files,
        "additions": total_additions,
        "deletions": total_deletions,
        "reversible": bool(files) and all(item["reversible"] for item in files),
        "undone": False,
    }


_DIFF_HUNK_RE = re.compile(
    r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(?P<label>.*)$"
)


_EXT_LANGUAGE_MAP = {
    ".py": "python",
    ".pyi": "python",
    ".js": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".html": "html",
    ".htm": "html",
    ".jinja": "html",
    ".xml": "html",
    ".svg": "html",
    ".css": "css",
    ".scss": "css",
    ".json": "json",
    ".sh": "bash",
    ".bash": "bash",
    ".zsh": "bash",
    ".rs": "rust",
    ".sql": "sql",
    ".md": "markdown",
    ".yml": "yaml",
    ".yaml": "yaml",
    ".toml": "toml",
}


def _language_for_path(path: str) -> str:
    ext = Path(str(path or "")).suffix.lower()
    return _EXT_LANGUAGE_MAP.get(ext, "")


def _structured_diff_files(diff: str, manifest_files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Turn a unified diff into compact, line-addressable review data."""
    manifest = {str(item.get("path") or ""): item for item in manifest_files}
    sections: dict[str, list[str]] = {}
    current_path = ""
    current_lines: list[str] = []

    def finish_section() -> None:
        if current_path:
            sections[current_path] = list(current_lines)

    for line in str(diff or "").splitlines():
        if line.startswith("diff --git "):
            finish_section()
            current_lines = [line]
            match = re.match(r"^diff --git a/(.+) b/(.+)$", line)
            current_path = match.group(2) if match else ""
            continue
        if current_path:
            current_lines.append(line)
            if line.startswith("+++ b/"):
                current_path = line[6:]
    finish_section()

    review_files: list[dict[str, Any]] = []
    for path, item in manifest.items():
        section = sections.get(path, [])
        hunks: list[dict[str, Any]] = []
        active_hunk: dict[str, Any] | None = None
        old_line = new_line = 0
        binary = any(line.startswith("Binary files ") or line == "GIT binary patch" for line in section)
        for line in section:
            match = _DIFF_HUNK_RE.match(line)
            if match:
                old_line = int(match.group(1))
                new_line = int(match.group(3))
                active_hunk = {
                    "header": line,
                    "old_start": old_line,
                    "new_start": new_line,
                    "lines": [],
                }
                hunks.append(active_hunk)
                continue
            if active_hunk is None or line.startswith(("---", "+++")):
                continue
            if line.startswith("+"):
                active_hunk["lines"].append(
                    {"kind": "addition", "old_line": None, "new_line": new_line, "content": line[1:]}
                )
                new_line += 1
            elif line.startswith("-"):
                active_hunk["lines"].append(
                    {"kind": "deletion", "old_line": old_line, "new_line": None, "content": line[1:]}
                )
                old_line += 1
            elif line.startswith(" "):
                active_hunk["lines"].append(
                    {"kind": "context", "old_line": old_line, "new_line": new_line, "content": line[1:]}
                )
                old_line += 1
                new_line += 1
            elif line.startswith("\\"):
                active_hunk["lines"].append(
                    {"kind": "meta", "old_line": None, "new_line": None, "content": line}
                )
        review_files.append(
            {
                **item,
                "path": path,
                "language": _language_for_path(path),
                "binary": binary,
                "diff": "\n".join(section),
                "hunks": hunks,
            }
        )
    return review_files


def development_change_review(chat_id: int) -> dict[str, Any]:
    project, metadata, _, _ = _dh()._project_and_scope(int(chat_id))
    execution = dict(metadata.get("execution") or {})
    changes = dict(execution.get("changes") or {})
    files = [item for item in changes.get("files", []) if isinstance(item, dict) and item.get("path")]
    root = _git_project_root(str(project.folder_location or ""))
    if root is None or not files:
        return {**changes, "diff": ""}
    paths = [str(item["path"]) for item in files]
    result = subprocess.run(
        ["git", "-C", str(root), "diff", "--no-ext-diff", "--unified=3", "HEAD", "--", *paths],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    diff = result.stdout
    for item in files:
        if item.get("status") != "??":
            continue
        path = (root / str(item["path"])).resolve()
        if path.is_file():
            body = path.read_text(encoding="utf-8", errors="replace")
            diff += f"\ndiff --git a/{item['path']} b/{item['path']}\nnew file mode 100644\n--- /dev/null\n+++ b/{item['path']}\n"
            line_count = len(body.splitlines())
            diff += f"@@ -0,0 +1,{line_count} @@\n"
            diff += "".join(f"+{line}\n" for line in body.splitlines())
    diff = diff[-120_000:]
    return {**changes, "diff": diff, "review_files": _dh()._structured_diff_files(diff, files)}


def undo_development_changes(chat_id: int) -> dict[str, Any]:
    project, metadata, _, _ = _dh()._project_and_scope(int(chat_id))
    execution = dict(metadata.get("execution") or {})
    changes = dict(execution.get("changes") or {})
    files = [item for item in changes.get("files", []) if isinstance(item, dict)]
    if changes.get("undone"):
        return {"ok": True, "already_undone": True, "changes": changes}
    if not files or not changes.get("reversible"):
        raise ValueError("This turn does not have an isolated, reversible change set.")
    root = _git_project_root(str(project.folder_location or ""))
    if root is None:
        raise ValueError("The project repository is not available.")
    for item in files:
        path = (root / str(item.get("path") or "")).resolve()
        try:
            path.relative_to(root)
        except ValueError as exc:
            raise ValueError("A reported file is outside the project repository.") from exc
        if _file_fingerprint(path) != item.get("after_fingerprint"):
            raise ValueError(f"{item.get('path')} changed after this turn. Review it before undoing.")
    for item in files:
        relative = str(item["path"])
        path = (root / relative).resolve()
        if item.get("status") == "??":
            if path.is_file():
                path.unlink()
                parent = path.parent
                while parent != root:
                    try:
                        parent.rmdir()
                    except OSError:
                        break
                    parent = parent.parent
        else:
            result = subprocess.run(
                ["git", "-C", str(root), "restore", "--source=HEAD", "--staged", "--worktree", "--", relative],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            if result.returncode:
                raise ValueError(result.stderr.strip() or f"Could not restore {relative}.")
    changes["undone"] = True
    changes["undone_at"] = utc_now_naive().isoformat()
    _dh()._update_execution(int(chat_id), job_id=str(execution.get("job_id") or "") or None, changes=changes)
    return {"ok": True, "changes": changes}


def revert_development_hunk(chat_id: int, file_path: str, hunk_index: int | None = None) -> dict[str, Any]:
    """Revert a single file or a single hunk from the current turn's change review."""
    project, metadata, _, _ = _dh()._project_and_scope(int(chat_id))
    root = _git_project_root(str(project.folder_location or ""))
    if root is None:
        raise ValueError("The project repository is not available.")
    rel = str(file_path or "").strip().lstrip("./")
    if not rel:
        raise ValueError("A file path is required.")
    target = (root / rel).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise ValueError("The requested file is outside the project repository.") from exc

    review = development_change_review(int(chat_id))
    review_files = review.get("review_files") or []
    entry = next((f for f in review_files if str(f.get("path") or "").lstrip("./") == rel), None)
    if entry is None:
        raise LookupError(f"No diff entry found for {rel}.")

    if hunk_index is None:
        if entry.get("status") == "??":
            if target.is_file():
                target.unlink()
        else:
            res = subprocess.run(
                ["git", "-C", str(root), "restore", "--source=HEAD", "--staged", "--worktree", "--", rel],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
            if res.returncode:
                raise ValueError(res.stderr.strip() or f"Could not revert {rel}.")
    else:
        hunks = entry.get("hunks") or []
        if not (0 <= int(hunk_index) < len(hunks)):
            raise ValueError(f"Hunk index {hunk_index} is out of range.")
        hunk = hunks[int(hunk_index)]
        patch_lines = [f"--- a/{rel}", f"+++ b/{rel}", str(hunk.get("header") or "")]
        for line in hunk.get("lines") or []:
            kind = str(line.get("kind") or "context")
            content = str(line.get("content") or "")
            if kind in ("addition", "add"):
                patch_lines.append(f"+{content}")
            elif kind in ("deletion", "del"):
                patch_lines.append(f"-{content}")
            elif kind == "meta":
                patch_lines.append(content)
            else:
                patch_lines.append(f" {content}")
        patch_text = "\n".join(patch_lines) + "\n"
        res = subprocess.run(
            ["git", "-C", str(root), "apply", "--reverse", "--whitespace=nowarn", "-"],
            input=patch_text,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if res.returncode:
            raise ValueError(res.stderr.strip() or f"Could not revert hunk {int(hunk_index) + 1} in {rel}.")

    refreshed = development_change_review(int(chat_id))
    return {"ok": True, "reverted": {"path": rel, "hunk_index": hunk_index}, "review": refreshed}



