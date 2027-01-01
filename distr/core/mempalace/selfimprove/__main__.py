"""CLI: python -m distr.core.mempalace.selfimprove {capture,nightly,review,pending,approve,reject} [id] [--dry-run] [--force] [--llm]"""

import argparse
import json
import sys

from distr.core.mempalace.selfimprove import approvals, capture, nightly, review


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="python -m distr.core.mempalace.selfimprove")
    p.add_argument("cmd", choices=["capture", "nightly", "review", "rsi", "pending", "approve", "reject"])
    p.add_argument("id", nargs="?", help="approve/reject: proposal id")
    p.add_argument("--allow-dirty", action="store_true", help="approve even if the target has uncommitted edits")
    p.add_argument("--note", default="")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--force", action="store_true", help="nightly: run even on an odd night; review: run even if already done today")
    p.add_argument("--llm", action="store_true", help="nightly --dry-run: still call the reviewer CLI")
    p.add_argument("--no-llm", action="store_true", help="review: skip the hosted DeepSeek ranking")
    p.add_argument("--scheduled", action="store_true", help="review: run only during the 06:00 SAST window")
    p.add_argument("--top", type=int, default=nightly.TOP_N)
    a = p.parse_args(argv)
    if a.cmd in ("approve", "reject") and not a.id:
        p.error(f"{a.cmd} needs a proposal id (see: pending)")
    if a.cmd == "pending":
        out = [{k: r.get(k) for k in ("id", "risk", "risk_reason", "target", "scope", "reason", "created")}
               for r in approvals.list_proposals("pending")]
    elif a.cmd == "approve":
        out = approvals.approve(a.id, allow_dirty=a.allow_dirty)
    elif a.cmd == "reject":
        out = approvals.reject(a.id, note=a.note)
    elif a.cmd == "capture":
        out = capture.run(dry_run=a.dry_run)
    elif a.cmd == "rsi":
        from distr.core.rsi.scheduler import run_scheduled_rsi_pass

        out = run_scheduled_rsi_pass(
            scheduled=a.scheduled,
            force=a.force,
            dry_run=a.dry_run,
            skip_tests=False,
        )
        if a.scheduled and out.get("skipped"):
            return 0
    elif a.cmd == "review":
        out = review.run(dry_run=a.dry_run, force=a.force, use_llm=False if a.no_llm else None,
                         scheduled=a.scheduled)
        if a.scheduled and out.get("skipped"):
            return 0
        if a.scheduled:
            try:
                from distr.core.rsi.scheduler import run_scheduled_rsi_pass

                out["rsi"] = run_scheduled_rsi_pass(
                    scheduled=True,
                    force=a.force,
                    dry_run=a.dry_run,
                )
            except Exception as exc:
                out["rsi_error"] = f"{type(exc).__name__}: {exc}"
    else:
        out = nightly.run(dry_run=a.dry_run, force=a.force, use_llm=True if a.llm else None, top_n=a.top)
    print(json.dumps(out, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
