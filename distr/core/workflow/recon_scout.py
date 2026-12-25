"""Bounded read-only reconnaissance for Development WorkItems.

Produces a Context Packet describing affected files, symbols, callers, tests,
conventions, workspace invariants, verification commands and uncertainty before
the first edit. It never writes to the repository and stops at explicit budgets.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Iterable

_SKIP_DIRS = {
    ".git", ".hg", ".svn", "node_modules", ".venv", "venv", "env", "__pycache__",
    "dist", "build", ".next", ".nuxt", ".cache", "coverage", ".pytest_cache",
    ".mypy_cache", ".ruff_cache", "vendor", "target", "data", "recordings", "models",
}
_TEXT_EXTENSIONS = {
    ".py", ".js", ".jsx", ".ts", ".tsx", ".css", ".scss", ".html", ".json", ".md",
    ".toml", ".yml", ".yaml", ".sh", ".sql", ".vue", ".svelte", ".txt", ".ini", ".cfg",
}
_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "into", "onto", "then", "than",
    "please", "also", "just", "should", "would", "could", "make", "fix", "update", "add",
    "change", "create", "implement", "build", "write", "remove", "delete", "check", "test",
    "run", "keep", "using", "use", "without", "before", "after", "when", "where", "what",
    "which", "should", "need", "needs", "want", "work", "task", "item", "items",
}
_TEST_HINT_RE = re.compile(r"(?i)(?:^|/)(?:tests?|__tests__)/|(?:^|/)test_[^/]+$|\.test\.|\.spec\.")


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def recon_enabled() -> bool:
    import os

    env = os.environ.get("DECISIONS_RECON_SCOUT", "").strip().lower()
    if env in {"1", "true", "yes", "on"}:
        return True
    if env in {"0", "false", "no", "off"}:
        return False
    try:
        from distr.core.settings import load_settings_from_db

        return bool((load_settings_from_db() or {}).get("recon_scout_enabled", True))
    except Exception:
        return True


def _keywords(text: str) -> list[str]:
    words = re.findall(r"[A-Za-z0-9_./-]{3,}", str(text or ""))
    out: list[str] = []
    for word in words:
        clean = word.strip(".-/").lower()
        if len(clean) < 3 or clean in _STOPWORDS:
            continue
        if clean not in out:
            out.append(clean)
        if len(out) >= 24:
            break
    return out


def _run_git(root: Path, args: list[str]) -> tuple[str, str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True, text=True, timeout=2.0, check=False,
        )
        return proc.stdout.strip(), proc.stderr.strip()
    except Exception as exc:
        return "", str(exc)


def _iter_files(root: Path, *, max_scan_files: int, deadline: float, clock) -> tuple[list[Path], bool]:
    files: list[Path] = []
    truncated = False
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS and not d.startswith(".cache"))
        for filename in sorted(filenames):
            if clock() >= deadline:
                truncated = True
                break
            path = Path(dirpath) / filename
            if path.suffix.lower() not in _TEXT_EXTENSIONS:
                continue
            files.append(path)
            if len(files) >= max_scan_files:
                truncated = True
                break
        if truncated:
            break
    return files, truncated


def _detect_test_commands(root: Path, supplied: Iterable[Any] | None) -> list[str]:
    supplied_list = [str(item).strip() for item in (supplied or []) if str(item).strip()]
    if supplied_list:
        return supplied_list
    commands: list[str] = []
    if (root / "pytest.ini").exists() or (root / "pyproject.toml").exists() or (root / "tests").is_dir():
        commands.append("pytest -q")
    if (root / "package.json").is_file():
        try:
            data = json.loads((root / "package.json").read_text(encoding="utf-8"))
            scripts = data.get("scripts") if isinstance(data, dict) else {}
            if isinstance(scripts, dict) and scripts.get("test"):
                commands.append("npm test")
        except Exception:
            pass
    return commands[:4]


def _extract_symbols(lines: list[str]) -> list[str]:
    symbols: list[str] = []
    pattern = re.compile(
        r"^\s*(?:async\s+)?(?:def|class|function|const|let|var|export\s+function|export\s+const)\s+"
        r"([A-Za-z_$][\w$]*)"
    )
    for line in lines:
        match = pattern.match(line)
        if match:
            symbol = match.group(1)
            if symbol and symbol not in symbols:
                symbols.append(symbol)
    return symbols[:20]


def _load_invariants(project_id: int | None, ticket_id: int | None, supplied: Iterable[Any] | None) -> list[str]:
    out = [str(item).strip() for item in (supplied or []) if str(item).strip()]
    if project_id is None and ticket_id is None:
        return out[:20]
    try:
        from distr.core.workspace_memory.state import load_state

        states = []
        if ticket_id is not None:
            states.append(load_state("tickets", ticket_id))
        if project_id is not None:
            states.append(load_state("projects", project_id))
        for state in states:
            for item in state.get("invariants") or []:
                rule = item.get("rule") if isinstance(item, dict) else item
                text = str(rule or "").strip()
                if text and text not in out:
                    out.append(text)
    except Exception:
        pass
    return out[:20]


def build_context_packet(
    project_root: str | Path,
    goal: str,
    *,
    acceptance: Iterable[Any] | None = None,
    non_goals: Iterable[Any] | None = None,
    affected_surfaces: Iterable[Any] | None = None,
    test_commands: Iterable[Any] | None = None,
    invariants: Iterable[Any] | None = None,
    project_id: int | None = None,
    ticket_id: int | None = None,
    max_files: int = 25,
    max_scan_files: int = 350,
    max_bytes: int = 600_000,
    max_seconds: float = 2.0,
    max_matches_per_file: int = 3,
    clock=time.monotonic,
) -> dict[str, Any]:
    """Scan the repository read-only and return a Context Packet."""
    started = clock()
    root = Path(project_root).expanduser()
    uncertainty: list[str] = []
    packet: dict[str, Any] = {
        "schema": 1,
        "generated_at": _now_iso(),
        "project_root": str(root),
        "goal": str(goal or "")[:1000],
        "git_head": "",
        "dirty_files": [],
        "affected_files": [],
        "symbols": [],
        "callers": [],
        "tests": [],
        "conventions": [],
        "invariants": _load_invariants(project_id, ticket_id, invariants),
        "test_commands": [],
        "uncertainty": uncertainty,
        "budget_usage": {"files_scanned": 0, "bytes_read": 0, "seconds": 0.0, "truncated": False},
    }
    if not root.is_dir():
        uncertainty.append("project root not found")
        return packet

    head, head_err = _run_git(root, ["rev-parse", "--short", "HEAD"])
    if head:
        packet["git_head"] = head
    else:
        uncertainty.append("not a git repository or HEAD unavailable")
    status, _ = _run_git(root, ["status", "--porcelain"])
    if status:
        dirty = []
        for line in status.splitlines():
            if not line.strip():
                continue
            parts = line.strip().split(maxsplit=1)
            if len(parts) == 2:
                dirty.append(parts[1].strip())
        packet["dirty_files"] = dirty[:40]

    conventions = [
        name for name in ("AGENTS.md", "CLAUDE.md", "README.md", "pyproject.toml",
                          "package.json", "pytest.ini", "tsconfig.json", "eslint.config.js")
        if (root / name).is_file()
    ]
    packet["conventions"] = conventions
    packet["test_commands"] = _detect_test_commands(root, test_commands)
    if not packet["test_commands"]:
        uncertainty.append("no verification command detected")

    supplied_surfaces = [str(item).strip() for item in (affected_surfaces or []) if str(item).strip()]
    if supplied_surfaces:
        packet["affected_files"] = supplied_surfaces[:max_files]
        for rel in supplied_surfaces[:max_files]:
            path = root / rel
            if path.is_file():
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")[:max_bytes]
                    packet["symbols"].extend(_extract_symbols(text.splitlines()))
                except OSError:
                    pass

    terms = _keywords(" ".join([
        str(goal or ""),
        " ".join(str(x) for x in (acceptance or [])),
        " ".join(str(x) for x in (non_goals or [])),
        " ".join(supplied_surfaces),
    ]))
    deadline = started + max(0.05, float(max_seconds))
    if not supplied_surfaces:
        files, truncated = _iter_files(root, max_scan_files=max_scan_files, deadline=deadline, clock=clock)
        packet["budget_usage"]["truncated"] = truncated
        if truncated:
            uncertainty.append("scan budget reached; reconnaissance was truncated")
        bytes_read = 0
        matches: list[dict[str, Any]] = []
        scanned = 0
        for path in files:
            if clock() >= deadline or bytes_read >= max_bytes or len(matches) >= max_files:
                packet["budget_usage"]["truncated"] = True
                uncertainty.append("file/time budget reached during reconnaissance")
                break
            try:
                size = path.stat().st_size
                if size > 250_000:
                    continue
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            scanned += 1
            bytes_read += len(text.encode("utf-8", errors="ignore"))
            lower = text.lower()
            if not terms or not any(term in lower for term in terms):
                continue
            rel = str(path.relative_to(root)).replace(os.sep, "/")
            lines = text.splitlines()
            hit_lines = []
            for index, line in enumerate(lines[:4000], start=1):
                lower_line = line.lower()
                if any(term in lower_line for term in terms):
                    hit_lines.append(f"{rel}:{index}: {line.strip()[:180]}")
                    if len(hit_lines) >= max_matches_per_file:
                        break
            matches.append({"file": rel, "lines": hit_lines, "symbols": _extract_symbols(lines)})
            if len(matches) >= max_files:
                break
        packet["budget_usage"]["files_scanned"] = scanned
        packet["budget_usage"]["bytes_read"] = bytes_read
        packet["affected_files"] = [m["file"] for m in matches][:max_files]
        for match in matches:
            for symbol in match["symbols"]:
                if symbol not in packet["symbols"]:
                    packet["symbols"].append(symbol)
            if _TEST_HINT_RE.search(match["file"]) and match["file"] not in packet["tests"]:
                packet["tests"].append(match["file"])
        symbols = list(packet["symbols"])
        if symbols:
            # Callers: files referencing a matched symbol other than its defining file.
            for path in files:
                if clock() >= deadline:
                    break
                try:
                    text = path.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
                rel = str(path.relative_to(root)).replace(os.sep, "/")
                if rel in packet["affected_files"]:
                    continue
                if any(symbol in text for symbol in symbols):
                    if rel not in packet["callers"]:
                        packet["callers"].append(rel)
                    if len(packet["callers"]) >= max_files:
                        break
        # Include test files next to matched files even if the goal did not name them.
        for rel in packet["affected_files"]:
            stem = Path(rel).stem
            if not stem or _TEST_HINT_RE.search(rel):
                continue
            for path in files:
                candidate = str(path.relative_to(root)).replace(os.sep, "/")
                if candidate in packet["tests"]:
                    continue
                if _TEST_HINT_RE.search(candidate) and stem.lower() in Path(candidate).name.lower():
                    packet["tests"].append(candidate)
                    if len(packet["tests"]) >= max_files:
                        break
        if not packet["affected_files"]:
            uncertainty.append("no matching files found for the request keywords")
    else:
        for rel in supplied_surfaces:
            if _TEST_HINT_RE.search(rel) and rel not in packet["tests"]:
                packet["tests"].append(rel)

    packet["symbols"] = packet["symbols"][:40]
    packet["callers"] = packet["callers"][:max_files]
    packet["tests"] = packet["tests"][:max_files]
    packet["budget_usage"]["seconds"] = round(max(0.0, clock() - started), 3)
    digest = hashlib.sha1(
        json.dumps(
            {k: packet.get(k) for k in ("project_root", "git_head", "affected_files", "symbols", "tests")},
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()[:12]
    packet["digest"] = digest
    return packet


def attach_recon_to_work_item(work_item: dict[str, Any], packet: dict[str, Any]) -> dict[str, Any]:
    work_item["recon"] = packet
    digest = str(packet.get("digest") or "")
    summary = summarize_context_packet(packet)
    for chunk in work_item.get("chunks") or []:
        if isinstance(chunk, dict):
            chunk["context_packet_ref"] = digest or None
            if summary:
                chunk["context_summary"] = summary
    try:
        from distr.core.workflow.queue_metrics import record_event

        record_event(
            "recon_completed",
            work_item_id=work_item.get("id"),
            affected_files=len(packet.get("affected_files") or []),
            symbols=len(packet.get("symbols") or []),
            tests=len(packet.get("tests") or []),
            truncated=bool((packet.get("budget_usage") or {}).get("truncated")),
            project_id=work_item.get("project_id"),
            altitude=work_item.get("altitude"),
            depth=work_item.get("depth"),
        )
    except Exception:
        pass
    return packet


def packet_for_work_item(work_item: dict[str, Any]) -> dict[str, Any] | None:
    packet = work_item.get("recon") if isinstance(work_item, dict) else None
    return packet if isinstance(packet, dict) else None


def summarize_context_packet(packet: dict[str, Any] | None, *, limit: int = 1800) -> str:
    if not isinstance(packet, dict):
        return ""
    files = list(packet.get("affected_files") or [])[:10]
    symbols = list(packet.get("symbols") or [])[:15]
    tests = list(packet.get("tests") or [])[:8]
    commands = list(packet.get("test_commands") or [])[:4]
    invariants = list(packet.get("invariants") or [])[:6]
    lines = ["Context packet:"]
    if files:
        lines.append("Affected files: " + ", ".join(str(x) for x in files))
    if symbols:
        lines.append("Symbols: " + ", ".join(str(x) for x in symbols))
    if tests:
        lines.append("Tests: " + ", ".join(str(x) for x in tests))
    if commands:
        lines.append("Test commands: " + "; ".join(str(x) for x in commands))
    if invariants:
        lines.append("Invariants: " + "; ".join(str(x) for x in invariants))
    if packet.get("uncertainty"):
        lines.append("Uncertainty: " + "; ".join(str(x) for x in packet["uncertainty"][:4]))
    return "\n".join(lines)[:limit]


def project_root_for_id(project_id: int | None) -> Path | None:
    if project_id is None:
        return None
    try:
        from distr.core.db import get_session
        from distr.core.db.projects import Project

        with get_session() as db:
            project = db.get(Project, int(project_id))
            if project is None:
                return None
            folder = str(getattr(project, "folder_location", "") or "").strip()
            if not folder:
                return None
            path = Path(folder).expanduser()
            return path if path.is_dir() else None
    except Exception:
        return None
