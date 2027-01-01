#!/usr/bin/env python3
"""Layer 3 RSI CLI: Isolated Worktree Self-Mutation Engine.

Contract (AGENTS.md):
- --json prints one JSON object on stdout.
- --dry-run evaluates inside a temporary detached worktree and writes nothing to disk.
- Exit codes: 0 = proposal evaluated cleanly, 1 = rejected/regressed, 2 = usage/error.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from distr.core.rsi.proposer import DEFAULT_PROPOSALS_DIR, run_rsi_proposal  # noqa: E402
from distr.core.rsi.scorecard import DEFAULT_SUITES  # noqa: E402


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Evaluate an RSI patch in an isolated detached worktree.")
    p.add_argument("--repo-root", type=Path, default=ROOT, help="Git repository root")
    p.add_argument("--benchmark", type=Path, required=True, help="Path to Layer 1 benchmark JSON")
    p.add_argument("--patch", type=Path, required=True, help="Path to unified diff patch file")
    p.add_argument("--suites", nargs="*", default=list(DEFAULT_SUITES), help="Pytest suite paths")
    p.add_argument("--skip-tests", action="store_true", help="Skip pytest suites (ratchet only)")
    p.add_argument("--out", type=Path, default=DEFAULT_PROPOSALS_DIR, help="Output directory for proposal JSON")
    p.add_argument("--dry-run", action="store_true", help="Evaluate without saving proposal JSON")
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit one JSON object on stdout")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        benchmark = json.loads(args.benchmark.read_text(encoding="utf-8"))
        proposal = run_rsi_proposal(
            benchmark=benchmark,
            patch_path=args.patch,
            repo_root=args.repo_root,
            suites=args.suites,
            skip_tests=args.skip_tests,
            out_dir=args.out,
            dry_run=args.dry_run,
        )
    except Exception as exc:
        if args.as_json:
            print(json.dumps({"ok": False, "error": f"{type(exc).__name__}: {exc}"}))
        else:
            print(f"Error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    payload = {
        "ok": True,
        "dry_run": bool(args.dry_run),
        "proposal": proposal,
    }
    if args.as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(
            f"RSI Proposal ({proposal['benchmark_id']}): status={proposal['status']} "
            f"changed={len(proposal['changed_files'])}"
        )
    return 0 if proposal["status"] == "evaluated" else 1


if __name__ == "__main__":
    raise SystemExit(main())
