"""Event-driven speculative shadow pre-execution for incoming proposals.

When an incoming proposal arrives, runs a fast, non-blocking background pass
before acceptance:
1. Classifies ticket complexity (trivial / standard / risky).
2. Maps candidate source files and matching test files in the linked repo.
3. Optionally pre-warms a clean Git worktree slot in ``WorktreePool``.
4. Caches the result so ``ticket_dispatch.build_ticket_run_item`` injects the
   pre-computed file map and test targets immediately on launch.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import re
import subprocess
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_CACHE_TTL_S = 1800  # 30 minutes
_STOPWORDS = frozenset({
    "the", "and", "for", "with", "that", "this", "from", "have", "been", "will",
    "when", "where", "what", "please", "thanks", "thank", "issue", "bug", "fix",
    "update", "change", "need", "needs", "should", "could", "would", "still",
    "not", "working", "broken", "error", "page", "screen", "button", "user",
})
_TOKEN_RE = re.compile(r"[a-zA-Z_][a-zA-Z0-9_.-]{2,}")

_lock = threading.Lock()
_cache: dict[str, tuple[float, dict[str, Any]]] = {}
_in_flight: set[str] = set()
_executor: ThreadPoolExecutor | None = None


@dataclass
class ShadowPreExecutionResult:
    proposal_key: str
    status: str = "ready"
    project_id: int | None = None
    project_folder: str = ""
    complexity: str = "standard"
    candidate_files: list[str] = field(default_factory=list)
    suggested_tests: list[str] = field(default_factory=list)
    warm_worktree_ready: bool = False
    hydrated_context_summary: str = ""
    duration_ms: int = 0
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _get_executor() -> ThreadPoolExecutor:
    global _executor
    with _lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="shadow-intake")
        return _executor


def _extract_keywords(text: str, *, limit: int = 12) -> list[str]:
    seen: list[str] = []
    for match in _TOKEN_RE.findall(str(text or "")):
        token = match.strip("._-").lower()
        if len(token) < 3 or token in _STOPWORDS:
            continue
        if token not in seen:
            seen.append(token)
        if len(seen) >= limit:
            break
    return seen


def _list_repo_files(project_folder: str) -> list[str]:
    folder = str(project_folder or "").strip()
    if not folder or not os.path.isdir(folder):
        return []
    try:
        res = subprocess.run(
            ["git", "-C", folder, "ls-files"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if res.returncode == 0 and res.stdout:
            return [line.strip() for line in res.stdout.splitlines() if line.strip()]
    except Exception:
        logger.debug("git ls-files failed for %s", folder, exc_info=True)
    # Fallback shallow walk if not a git repo
    files: list[str] = []
    root = Path(folder)
    for path in root.rglob("*"):
        if len(files) >= 2000:
            break
        if path.is_file() and ".git" not in path.parts and "node_modules" not in path.parts:
            files.append(str(path.relative_to(root)))
    return files


def _is_test_path(rel_path: str) -> bool:
    low = rel_path.lower()
    name = Path(low).name
    return (
        low.startswith("tests/")
        or "/tests/" in low
        or "/__tests__/" in low
        or name.startswith("test_")
        or name.endswith("_test.py")
        or ".test." in name
        or ".spec." in name
    )


def map_candidate_files_and_tests(
    project_folder: str,
    text: str,
    *,
    max_files: int = 8,
    max_tests: int = 6,
) -> tuple[list[str], list[str]]:
    """Deterministically rank candidate source files and matching test files."""
    keywords = _extract_keywords(text)
    if not keywords or not project_folder:
        return [], []
    all_files = _list_repo_files(project_folder)
    if not all_files:
        return [], []

    scored_src: list[tuple[int, str]] = []
    scored_tests: list[tuple[int, str]] = []
    for rel in all_files:
        low = rel.lower()
        basename = Path(low).stem
        score = 0
        for kw in keywords:
            if kw == basename or kw == Path(low).name:
                score += 6
            elif kw in basename:
                score += 4
            elif kw in low:
                score += 2
        if score <= 0:
            continue
        if _is_test_path(rel):
            scored_tests.append((score, rel))
        else:
            scored_src.append((score, rel))

    scored_src.sort(key=lambda item: (-item[0], len(item[1]), item[1]))
    top_src = [rel for _, rel in scored_src[:max_files]]

    # Boost tests whose stem references any top candidate source file stem
    src_stems = {Path(f).stem.lower() for f in top_src if len(Path(f).stem) >= 3}
    if src_stems:
        existing_test_map = {rel: sc for sc, rel in scored_tests}
        for rel in all_files:
            if not _is_test_path(rel):
                continue
            low = rel.lower()
            boost = sum(5 for stem in src_stems if stem in low)
            if boost > 0:
                existing_test_map[rel] = existing_test_map.get(rel, 0) + boost
        scored_tests = [(sc, rel) for rel, sc in existing_test_map.items()]

    scored_tests.sort(key=lambda item: (-item[0], len(item[1]), item[1]))
    top_tests = [rel for _, rel in scored_tests[:max_tests]]
    return top_src, top_tests


def _classify_complexity(text: str, *, has_repo: bool) -> str:
    try:
        from distr.core.workflow.phases import classify

        raw = str(classify(text, has_repo_target=has_repo) or "").strip().lower()
        if raw in {"heavy", "critical"}:
            return "risky"
        if raw in {"light", "trivial", "simple"}:
            return "trivial"
    except Exception:
        pass
    return "standard"


def run_shadow_pre_execution(
    *,
    proposal_key: str,
    title: str,
    description: str = "",
    project_id: int | None = None,
    project_folder: str = "",
    warm_worktree: bool = False,
    worktree_pool: Any = None,
) -> ShadowPreExecutionResult:
    """Execute the fast speculative shadow pass and store it in the cache."""
    started = time.monotonic()
    key = str(proposal_key or "").strip()
    combined = f"{title or ''}\n\n{description or ''}".strip()
    complexity = _classify_complexity(combined, has_repo=bool(project_folder))
    candidate_files, suggested_tests = map_candidate_files_and_tests(project_folder, combined)

    warm_ready = False
    if warm_worktree and project_folder and os.path.isdir(project_folder):
        try:
            pool = worktree_pool
            if pool is None:
                from distr.core.workflow.development_worktree import get_worktree_pool

                pool = get_worktree_pool()
            pool.warm(project_folder, count=1)
            warm_ready = True
        except Exception:
            logger.debug("Shadow worktree warm skipped for %s", project_folder, exc_info=True)

    summary_lines = [f"Pre-triaged complexity: {complexity}"]
    if candidate_files:
        summary_lines.append("Likely files: " + ", ".join(candidate_files[:6]))
    if suggested_tests:
        summary_lines.append("Suggested tests: " + ", ".join(suggested_tests[:4]))
    if warm_ready:
        summary_lines.append("Warm Git worktree: ready")

    result = ShadowPreExecutionResult(
        proposal_key=key,
        status="ready",
        project_id=project_id,
        project_folder=str(project_folder or ""),
        complexity=complexity,
        candidate_files=candidate_files,
        suggested_tests=suggested_tests,
        warm_worktree_ready=warm_ready,
        hydrated_context_summary="\n".join(summary_lines),
        duration_ms=int((time.monotonic() - started) * 1000),
        created_at=datetime.now(timezone.utc).isoformat(),
    )
    if key:
        with _lock:
            _cache[key] = (time.monotonic() + DEFAULT_CACHE_TTL_S, result.to_dict())
    return result


def enqueue_shadow_pre_execution(
    *,
    proposal_key: str,
    title: str,
    description: str = "",
    project_id: int | None = None,
    project_folder: str = "",
    warm_worktree: bool = False,
    worktree_pool: Any = None,
    on_ready=None,
) -> bool:
    """Queue a non-blocking speculative shadow pass (deduplicated per proposal_key)."""
    key = str(proposal_key or "").strip()
    if not key:
        return False
    with _lock:
        if key in _in_flight:
            return False
        _in_flight.add(key)

    def _worker() -> None:
        try:
            res = run_shadow_pre_execution(
                proposal_key=key,
                title=title,
                description=description,
                project_id=project_id,
                project_folder=project_folder,
                warm_worktree=warm_worktree,
                worktree_pool=worktree_pool,
            )
            if callable(on_ready):
                on_ready(res)
            else:
                try:
                    from distr.gui.web.routes.chat import publish_topic_event_threadsafe

                    publish_topic_event_threadsafe("incoming", {
                        "type": "shadow_pre_execution_ready",
                        "proposal_key": key,
                        "complexity": res.complexity,
                        "candidate_files": res.candidate_files[:4],
                        "warm_worktree_ready": res.warm_worktree_ready,
                    })
                except Exception:
                    pass
        except Exception:
            logger.debug("Shadow pre-execution failed for %s", key, exc_info=True)
        finally:
            with _lock:
                _in_flight.discard(key)

    _get_executor().submit(_worker)
    return True


def get_shadow_result(
    *,
    proposal_key: str | None = None,
    ticket_id: int | None = None,
    external_id: str | None = None,
) -> dict[str, Any] | None:
    """Look up a fresh speculative shadow result by proposal_key, ticket_id, or external_id."""
    candidates = []
    if proposal_key:
        candidates.append(str(proposal_key).strip())
    if ticket_id is not None:
        candidates.append(f"ticket:{int(ticket_id)}")
        candidates.append(str(int(ticket_id)))
    if external_id:
        candidates.append(str(external_id).strip())

    now = time.monotonic()
    with _lock:
        for key in candidates:
            entry = _cache.get(key)
            if entry is None:
                continue
            expires_at, payload = entry
            if expires_at >= now:
                return dict(payload)
            _cache.pop(key, None)
    return None


def list_shadow_results() -> list[dict[str, Any]]:
    now = time.monotonic()
    with _lock:
        active = []
        for key, (expires_at, payload) in list(_cache.items()):
            if expires_at >= now:
                active.append(dict(payload))
            else:
                _cache.pop(key, None)
        return active


def clear_shadow_cache_for_tests() -> None:
    with _lock:
        _cache.clear()
        _in_flight.clear()
