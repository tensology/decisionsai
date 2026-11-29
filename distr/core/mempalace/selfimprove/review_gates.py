"""Replay the mechanical parts of G2, G3 and G4 for daily review.

The optional private review-replays.json maps ticket numbers to a checkout
(`repo`), `tests` (`command` with {tests}, `named`, optional `import_regex`),
and `read_urls` keyed by the permitted environment name. The claims check can
run from the packet alone. A missing replay configuration is reported blocked.
"""

import hashlib
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

from distr.core.kanban import validation


GATES = ("G2", "G3", "G4")
SCRIPTS = Path(__file__).resolve().parents[4] / "scripts"
CHECKERS = {"anthropic", "codex", "deepseek", "google", "ollama", "openai", "openrouter", "owner"}


def _replay_config(root):
    # Commands and deployment readers are local operator configuration. Evidence
    # packets are data and can never supply executable arguments for a replay.
    config = root / "review-replays.json"
    try:
        info = config.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            return {}
        return validation._read_json(config)
    except (OSError, ValueError):
        return {}


def _script(script, arguments, timeout):
    try:
        result = subprocess.run(
            [sys.executable, str(SCRIPTS / script), *map(str, arguments)],
            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=timeout, check=False,
        )
        receipt = json.loads(result.stdout)
        if isinstance(receipt, dict) and (result.returncode, receipt.get("result")) in {
            (0, "pass"), (1, "fail"), (2, "blocked"), (2, "incomplete"),
        }:
            return "blocked" if result.returncode == 2 else receipt["result"]
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return "blocked"


def _g2(directory, packet, replay):
    validation._g2(directory, packet)
    if packet["contract"]["read_only"]:
        return "skipped"
    settings = replay["tests"]
    command = settings["command"]
    named = settings["named"]
    if not isinstance(command, str) or not isinstance(named, list) or not named or not all(
        isinstance(test, str) and test for test in named
    ):
        return "blocked"
    args = [replay["repo"], packet["base_commit"], packet["head_commit"], "--test-cmd", command]
    for test in named:
        args.extend(("--named-test", test))
    if "import_regex" in settings:
        args.extend(("--import-regex", settings["import_regex"]))
    return _script("enforce_3_revert_test.py", args, 1200)


def _g3(directory, packet, replay):
    validation._g3(directory, packet)
    contract = packet["contract"]
    if contract["read_only"]:
        return "skipped"
    repo, fix = replay["repo"], packet["head_commit"]
    ancestry = _script("enforce_1_ancestry.py", [repo, fix], 150)
    if ancestry != "pass":
        return ancestry
    for environment in contract["land_on"]:
        endpoint = replay.get("read_urls", {}).get(environment)
        if not isinstance(endpoint, str) or not endpoint:
            return "blocked"
        result = _script(
            "enforce_4_live_deploy.py",
            [repo, environment, "--url", endpoint, "--fix-commit", fix, "--accept-descendant"],
            150,
        )
        if result != "pass":
            return result
    return "pass"


def _g4(directory, packet, replay):
    report = packet["report"]
    validation._artifact(directory, report["artifact"])
    files = validation._claims_inputs(directory, packet)
    paths = [files[item] or "-" for item in ("claims", "ancestry", "deploy", "run")]
    result = _script("enforce_5_claims.py", paths, 30)
    if result == "pass":
        validation._g4(directory, packet)
    return result


def _evaluate(check, directory, packet, replay):
    try:
        return check(directory, packet, replay)
    except (validation.EvidenceMissing, KeyError, TypeError, AttributeError, OSError):
        return "blocked"
    except ValueError:
        return "fail"


def _read_ticket(directory, ticket):
    try:
        raw = (directory / "validation.json").read_bytes()
        packet = json.loads(raw)
        if not isinstance(packet, dict) or packet.get("ticket_id") != ticket:
            return {}
        return packet
    except (OSError, ValueError):
        return {}


def review(lane_events, config_root):
    tickets = {}
    for event in lane_events:
        fields = event.get("fields", {})
        ticket = fields.get("ticket_id")
        lane = str(fields.get("to_lane") or "").strip().casefold()
        if type(ticket) is int and ticket > 0 and lane in validation._QA_NAMES | validation._COMPLETE_NAMES:
            tickets.setdefault(ticket, event.get("ref", "lane_changes"))
    replays = _replay_config(config_root) if tickets else {}
    results = []
    for ticket, ref in tickets.items():
        directory = validation.ticket_evidence_dir(ticket)
        packet = _read_ticket(directory, ticket)
        checker = packet.get("checker")
        checker = checker if isinstance(checker, dict) else {}
        provider = "owner" if checker.get("kind") == "owner" else checker.get("provider")
        provider = provider if isinstance(provider, str) and provider in CHECKERS else "unattributed"
        replay = replays.get(str(ticket)) or {}
        prior = validation.inspect_ticket_validation(ticket) or {}
        accepted_gate = (prior.get("acceptance") or {}).get("gate")
        cited = checker.get("citations")
        cited = cited if isinstance(cited, dict) else {}
        for gate, check in zip(GATES, (_g2, _g3, _g4), strict=True):
            result = _evaluate(check, directory, packet, replay)
            results.append({
                "ticket": ticket, "gate": gate, "checker": provider, "result": result, "evidence": ref,
                "false_pass": result == "fail" and bool(cited.get(gate)) and accepted_gate != gate,
            })
    return results


def findings(results):
    return [
        {
            "category": "false_gate_pass", "severity": 5, "count": 1, "evidence": [row["evidence"]],
            "title": f"Ticket #{row['ticket']} {row['gate']} false pass ({row['checker']})",
            "suggested_fix": f"Route the next {row['gate']} check to a different checker and review this ticket's evidence.",
            "file_hints": ["distr/core/kanban/validation.py"],
        }
        for row in results if row["false_pass"]
    ]


def record_counts(state, day, results):
    recorded = state.get("false_pass_reviews")
    if not isinstance(recorded, dict):
        recorded = {}
        state["false_pass_reviews"] = recorded
    for row in results:
        if row["false_pass"]:
            key = f"{day}:{row['ticket']}:{row['gate']}"
            recorded.setdefault(key, row["checker"])
    counts = {}
    for checker in recorded.values():
        if isinstance(checker, str) and (checker in CHECKERS or checker == "unattributed"):
            counts[checker] = counts.get(checker, 0) + 1
    state["false_passes_by_checker"] = counts
    return counts
