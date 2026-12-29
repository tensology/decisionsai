#!/usr/bin/env python3
"""Repeatable mutation harness for tests/properties.

Creates a throwaway detached git worktree outside the repo, overlays the current
working-tree changes (so uncommitted tests and harnesses are included), applies
each mutation from mutations.json one at a time, runs the targeted tests, and
reports CAUGHT / SURVIVED / ERROR.

Never writes to the real working tree, never commits, never creates .bak files.
The worktree is removed afterwards, including on failure.

Exit code is non-zero if any mutation SURVIVES or errors.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path


HERE = Path(__file__).resolve().parent
DEFAULT_LIST = HERE / "mutations.json"


def _repo_root() -> Path:
    out = subprocess.check_output(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=HERE,
        text=True,
    ).strip()
    return Path(out).resolve()


def _git(repo: Path, args: list[str], check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=check,
        text=True,
        capture_output=True,
    )


def _overlay_working_tree(repo: Path, worktree: Path) -> int:
    """Copy current working-tree modifications and untracked files into the worktree."""
    changed = _git(repo, ["diff", "--name-only", "HEAD"]).stdout.splitlines()
    untracked = _git(repo, ["ls-files", "--others", "--exclude-standard"]).stdout.splitlines()
    copied = 0
    for rel in [*changed, *untracked]:
        rel = rel.strip()
        if not rel or rel.endswith(".bak"):
            continue
        src = repo / rel
        dst = worktree / rel
        if not src.exists():
            if dst.exists() or dst.is_symlink():
                dst.unlink()
            continue
        if src.is_dir():
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
        copied += 1
    return copied


def _apply(path: Path, spec: dict) -> None:
    original = path.read_text(encoding="utf-8")
    find = spec["find"]
    replace = spec["replace"]
    count = spec.get("count")
    if find not in original:
        raise RuntimeError(f"needle not found in {spec['file']}: {find!r}")
    if count is None:
        mutated = original.replace(find, replace)
    else:
        mutated = original.replace(find, replace, int(count))
    if spec.get("append"):
        mutated += spec["append"]
    if mutated == original:
        raise RuntimeError(f"mutation did not change {spec['file']}")
    path.write_text(mutated, encoding="utf-8")


def _run_tests(python: str, worktree: Path, tests: list[str], timeout: int) -> tuple[int, str]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [python, "-m", "pytest", *tests, "-q", "--tb=line", "-p", "no:cacheprovider"],
        cwd=worktree,
        text=True,
        capture_output=True,
        timeout=timeout,
        env=env,
    )
    lines = [line for line in (proc.stdout or "").splitlines() if line.strip()]
    summary = lines[-1] if lines else (proc.stderr or "")[-200:]
    return proc.returncode, summary


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--list", type=Path, default=DEFAULT_LIST)
    parser.add_argument("--only", action="append", default=[], help="Run only these mutation ids")
    parser.add_argument("--timeout", type=int, default=420)
    parser.add_argument("--python", default=sys.executable)
    args = parser.parse_args()

    repo = _repo_root()
    specs = json.loads(args.list.read_text(encoding="utf-8"))["mutations"]
    if args.only:
        wanted = set(args.only)
        specs = [s for s in specs if s["id"] in wanted]
        missing = wanted - {s["id"] for s in specs}
        if missing:
            print(f"Unknown mutation ids: {sorted(missing)}", file=sys.stderr)
            return 2

    parent = Path(tempfile.mkdtemp(prefix="decisions-mutations-"))
    worktree = parent / "wt"
    if repo in worktree.resolve().parents or worktree.resolve() == repo:
        shutil.rmtree(parent, ignore_errors=True)
        print("Refusing to create a worktree inside the repo", file=sys.stderr)
        return 2

    results = []
    started = time.monotonic()
    try:
        _git(repo, ["worktree", "add", "--detach", str(worktree), "HEAD"])
        copied = _overlay_working_tree(repo, worktree)
        print(f"Worktree: {worktree}")
        print(f"Overlaid {copied} working-tree files from {repo}")

        baseline_targets = sorted({t for spec in specs for t in spec["tests"]})
        base_rc, base_summary = _run_tests(args.python, worktree, baseline_targets, args.timeout)
        print(f"Baseline targeted tests: {'PASS' if base_rc == 0 else 'FAIL'} | {base_summary}")
        if base_rc != 0:
            print("Baseline failed; mutation results would be meaningless.", file=sys.stderr)
            return 2

        for spec in specs:
            target = worktree / spec["file"]
            snapshot = target.read_bytes()
            t0 = time.monotonic()
            status = "ERROR"
            summary = ""
            try:
                _apply(target, spec)
                rc, summary = _run_tests(args.python, worktree, spec["tests"], args.timeout)
                status = "CAUGHT" if rc != 0 else "SURVIVED"
            except Exception as exc:
                summary = str(exc)
                status = "ERROR"
            finally:
                target.write_bytes(snapshot)
            elapsed = time.monotonic() - t0
            row = {
                "id": spec["id"],
                "slice": spec.get("slice", ""),
                "file": spec["file"],
                "tests": spec["tests"],
                "status": status,
                "seconds": round(elapsed, 2),
                "summary": summary,
            }
            results.append(row)
            print(
                f"{status:8} | {spec['id']:7} | slice {spec.get('slice', ''):3} | "
                f"{spec['file']} | {elapsed:.2f}s | {summary}"
            )
    finally:
        _git(repo, ["worktree", "remove", "--force", str(worktree)], check=False)
        shutil.rmtree(parent, ignore_errors=True)
        _git(repo, ["worktree", "prune"], check=False)

    caught = sum(1 for r in results if r["status"] == "CAUGHT")
    survived = sum(1 for r in results if r["status"] == "SURVIVED")
    errors = sum(1 for r in results if r["status"] == "ERROR")
    total = time.monotonic() - started
    print(
        f"TOTAL {len(results)} | CAUGHT {caught} | SURVIVED {survived} | "
        f"ERROR {errors} | {total:.2f}s"
    )
    return 0 if results and survived == 0 and errors == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
