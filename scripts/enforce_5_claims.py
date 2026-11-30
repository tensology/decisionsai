#!/usr/bin/env python3
"""Compare report claims to the structured gate outputs and recorded run outcome."""

import argparse
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

_SECRET_ASSIGNMENT = re.compile(
    r"(?im)^(\s*(?:[\w./-]*:\d+:|\d+[:|])?\s*(?:export\s+)?[\w.-]*(?:pass(?:word|wd)?|secret|token|api[_-]?key|private[_-]?key|credential|pwd|dsn|auth)[\w.-]*\s*[:=]\s*)(\S.*)$"
)
_SECRET_JSON = re.compile(
    r"(?i)([\"'][\w.-]*(?:pass(?:word|wd)?|secret|token|api[_-]?key|credential|pwd)[\w.-]*[\"']\s*:\s*)([\"'])[^\"'\n]*\2"
)
_SECRET_URL = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://[^\s:/@]+:)[^\s@/]+@")
_SECRET_TOKEN = re.compile(
    r"(?i)\b(?:sk-[a-z0-9_-]{12,}|sk_(?:live|test)_[a-z0-9]{12,}|xox[baprs]-[a-z0-9-]{12,}|gh[pousr]_[a-z0-9]{12,}|"
    r"AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,})\b|-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
)


def redact_secrets(text: str) -> str:
    """Mask secret values in tool output and logs; keep the key names readable."""
    value = str(text or "")
    if not value:
        return value
    value = _SECRET_TOKEN.sub("[redacted]", value)
    value = _SECRET_URL.sub(r"\1[redacted]@", value)
    value = _SECRET_JSON.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]{m.group(2)}", value)
    return _SECRET_ASSIGNMENT.sub(lambda m: m.group(1) + "[redacted]", value)


_STOP_SECRET_FIELD = re.compile(r"(?i)key|token|secret|password|auth|sig|cookie|dsn|connection_string")
_STOP_QUERY = re.compile(r"([?&])([^=&#\s]+)=([^&#\s\"']*)")
_STOP_INLINE_SECRET = re.compile(
    r"""(?ix)(["']?\b[\w.-]*(?:key|token|secret|password|auth|sig|dsn|connection_string)[\w.-]*["']?\s*[:=]\s*)"""
    r"""(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s&#,;]+)"""
)
_STOP_AUTH_VALUE = re.compile(r"(?i)\bbearer\s+[^\s,;\"']+|\b(?:set-)?cookie\s*[:=][^\r\n]*")
_STOP_CONNECTION = re.compile(r"(?i)\b(?:postgres(?:ql)?|mysql|mssql|mongodb(?:\+srv)?|redis(?:s)?)(?:\+[\w.-]+)?://[^\s\"'<>]+")



def redact_stop_report(value):
    """Standalone copy of the stop-report field rule; no application imports."""
    if isinstance(value, dict):
        return {key: "[REDACTED]" if _STOP_SECRET_FIELD.search(str(key)) or key in {"args", "arguments"}
                else redact_stop_report(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_stop_report(item) for item in value]
    if not isinstance(value, str):
        return value
    value = _STOP_CONNECTION.sub("[REDACTED]", value)
    value = _STOP_AUTH_VALUE.sub("[REDACTED]", value)
    value = _STOP_QUERY.sub(lambda match: f"{match[1]}{match[2]}=[REDACTED]"
                            if _STOP_SECRET_FIELD.search(match[2]) else match[0], value)
    value = _STOP_INLINE_SECRET.sub(lambda match: f"{match[1]}[REDACTED]", value)
    return redact_secrets(value).replace("[redacted]", "[REDACTED]")



class Parser(argparse.ArgumentParser):
    def print_help(self, file=None):
        super().print_help(file=sys.stderr)

    def exit(self, status=0, message=None):
        raise ValueError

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
    (report, report_hash), (run, run_hash) = map(read_json, (args.report, args.run))
    if args.ancestry == "-" and not args.read_only:
        raise ValueError
    ancestry, ancestry_hash = (None, None) if args.ancestry == "-" else read_json(args.ancestry)
    deploy, deploy_hash = (None, None) if args.deploy == "-" else read_json(args.deploy)
    status = run.get("run_status")
    if status not in {"completed", "timeout", "paused", "cancelled", "interrupted", "crashed", "stale",
                      "round_limit", "wedged_tool", "run_cap"}:
        raise ValueError
    if report.get("status") not in {"complete", "INCOMPLETE"} or not isinstance(report.get("items"), list):
        raise ValueError
    if ancestry is not None:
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
        if state == "done" and not args.read_only and ancestry["result"] != "pass":
            violations.append("done_requires_ancestry")
        if live and args.read_only:
            violations.append("read_only_cannot_claim_live")
        elif live and (deploy is None or deploy["result"] != "pass"):
            violations.append("live_requires_deploy_read")
        elif live and item.get("environment") is not None and item["environment"] != deploy.get("env"):
            violations.append("live_requires_named_environment_read")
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
    parser.add_argument("--read-only", action="store_true", help="investigation findings require no landing ancestry")
    try:
        code, fields = check(parser.parse_args())
    except (OSError, ValueError, TypeError):
        code, fields = 2, {"contradictions": [], "run_status": None}
    print(("All claims agree with the inputs.", "One or more claims contradict the inputs.", "Run incomplete or a required input is invalid.")[code], file=sys.stderr)
    result = "incomplete" if code == 2 and fields["run_status"] else ("pass", "fail", "blocked")[code]
    print(json.dumps(redact_stop_report({"check": "claims", "result": result,
                      "timestamp_utc": datetime.now(timezone.utc).isoformat(), **fields})))
    return code


if __name__ == "__main__":
    sys.exit(main())
