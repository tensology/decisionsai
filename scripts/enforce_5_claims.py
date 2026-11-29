#!/usr/bin/env python3
"""Compare report claims to the structured gate outputs and recorded run outcome."""

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError


def read_json(path):
    contents = Path(path).read_bytes()
    obj = json.loads(contents)
    if not isinstance(obj, dict):
        raise ValueError
    return obj, hashlib.sha256(contents).hexdigest()


def check_gate_receipt(receipt, check_name, result_field, commit_fields):
    result = receipt.get("result")
    timestamp = receipt.get("timestamp_utc")
    if receipt.get("check") != check_name or not isinstance(timestamp, str):
        raise ValueError
    if datetime.fromisoformat(timestamp).utcoffset() is None:
        raise ValueError
    if result == "blocked" and receipt.get(result_field) is None:
        return
    if result not in {"pass", "fail"} or receipt.get(result_field) is not (result == "pass"):
        raise ValueError
    for name in commit_fields:
        commit = receipt.get(name)
        if not isinstance(commit, str) or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit):
            raise ValueError


def check(args):
    (report, report_hash), (ancestry, ancestry_hash), (run, run_hash) = map(
        read_json, (args.report, args.ancestry, args.run)
    )
    deploy, deploy_hash = (None, None) if args.deploy == "-" else read_json(args.deploy)
    status = run.get("run_status")
    if status not in {"completed", "timeout", "paused", "cancelled", "interrupted", "crashed", "stale",
                      "round_limit", "wedged_tool", "run_cap"}:
        raise ValueError
    if report.get("status") not in {"complete", "INCOMPLETE"} or not isinstance(report.get("items"), list):
        raise ValueError
    check_gate_receipt(ancestry, "ancestry", "is_ancestor", ("fix_commit", "main_head"))
    if deploy is not None:
        check_gate_receipt(deploy, "live_deploy", "match", ("deployed_commit", "main_head"))
    contradictions = []
    if status != "completed" and report["status"] != "INCOMPLETE":
        contradictions.append({"id": None, "rule": "stopped_run_reported_complete"})
    seen = set()
    for position, item in enumerate(report["items"], 1):
        if not isinstance(item, dict) or not isinstance(item.get("id"), (str, int)) or isinstance(item["id"], bool):
            raise ValueError
        item_id = str(item["id"])
        if not item_id.strip() or item_id in seen:
            raise ValueError
        seen.add(item_id)
        state = item.get("state")
        live = item.get("live")
        if state not in {"done", "not-done", "skipped"} or type(live) is not bool:
            raise ValueError
        violations = []
        if state == "done" and ancestry["result"] != "pass":
            violations.append("done_requires_ancestry")
        if live and (deploy is None or deploy["result"] != "pass"):
            violations.append("live_requires_deploy_read")
        if state == "skipped" and not (isinstance(item.get("reason"), str) and item["reason"].strip()):
            violations.append("skipped_requires_reason")
        if status != "completed" and (state == "done" or live):
            violations.append("stopped_run_cannot_claim_done_or_live")
        # A report author can place protected data in an arbitrary identifier.
        # Return the position to identify the offending item without echoing it.
        contradictions.extend({"id": position, "rule": rule} for rule in violations)
    code = 1 if contradictions else 0 if status == "completed" and report["status"] == "complete" else 2
    return code, {"contradictions": contradictions, "run_status": status,
                  "input_sha256": {"claims": report_hash, "ancestry": ancestry_hash,
                                   "deploy": deploy_hash, "run": run_hash}}


def main():
    parser = Parser(description=__doc__, epilog="Contradiction IDs are 1-based item positions.")
    parser.add_argument("report")
    parser.add_argument("ancestry")
    parser.add_argument("deploy", help="deployment receipt, or '-' when no deployment applies")
    parser.add_argument("run")
    try:
        code, fields = check(parser.parse_args())
    except (OSError, ValueError, TypeError):
        code, fields = 2, {"contradictions": [], "run_status": None}
    print(("All claims agree with the inputs.", "One or more claims contradict the inputs.", "Run incomplete or a required input is invalid.")[code], file=sys.stderr)
    result = "incomplete" if code == 2 and fields["run_status"] else ("pass", "fail", "blocked")[code]
    print(json.dumps({"check": "claims", "result": result,
                      "timestamp_utc": datetime.now(timezone.utc).isoformat(), **fields}))
    return code


if __name__ == "__main__":
    sys.exit(main())
