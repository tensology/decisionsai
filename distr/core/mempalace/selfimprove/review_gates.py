"""Replay the mechanical parts of G2, G3 and G4 for daily review.

Replay arguments come from digest-bound checker execution receipts in the
canonical evidence packet. Missing execution evidence is reported blocked.
"""

import argparse
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from datetime import datetime, timezone
from tempfile import TemporaryDirectory, TemporaryFile

from distr.core.kanban import validation


GATES = ("G2", "G3", "G4")
SCRIPTS = Path(__file__).resolve().parents[4] / "scripts"
CHECKERS = {"anthropic", "codex", "deepseek", "google", "ollama", "openai", "openrouter", "owner"}
MAX_REPLAY_BYTES = 512 * 1024 * 1024


def _trusted_repository(packet):
    from distr.core.db import get_session
    from distr.core.db.projects import Project
    from distr.core.kanban.canonical_launch import read_canonical_launch

    with get_session() as db:
        captured = read_canonical_launch(db, packet["launch"]["session_id"])
        project = db.get(Project, packet["project_id"])
        root = captured.get("execution_root") or (project.folder_location if project else None)
    if not root:
        raise validation.EvidenceMissing("The captured execution repository is unavailable.")
    return str(Path(root).resolve(strict=True))


def _replay_config(directory, packet):
    replay = {}
    checker = packet.get("checker") or {}
    for reference in (checker.get("runs") or {}).values():
        try:
            receipt = validation._receipt(directory, reference, "checker_run")
            if receipt.get("checker_identity") != checker.get("session_id"):
                continue
            command = shlex.split(receipt["command"])
            if len(command) < 3:
                continue
            script = Path(command[1]).name
            args = command[2:]
            if script == "enforce_3_revert_test.py":
                parser = argparse.ArgumentParser(exit_on_error=False, add_help=False)
                for name in ("repo", "base", "fix"):
                    parser.add_argument(name)
                parser.add_argument("--test-cmd", required=True)
                parser.add_argument("--named-test", action="append", required=True)
                parser.add_argument("--import-regex")
                parsed = parser.parse_args(args)
                if parsed.base != packet.get("base_commit") or parsed.fix != packet.get("head_commit"):
                    continue
                replay.update(repo=parsed.repo, tests={"command": parsed.test_cmd, "named": parsed.named_test})
                if parsed.import_regex:
                    replay["tests"]["import_regex"] = parsed.import_regex
            elif script == "enforce_1_ancestry.py" and len(args) == 2 and args[1] == packet.get("head_commit"):
                replay.setdefault("repo", args[0])
            elif script == "enforce_4_live_deploy.py" and len(args) >= 4 and args[2] == "--url":
                replay.setdefault("repo", args[0])
                replay.setdefault("read_urls", {})[args[1]] = args[3]
        except (validation.EvidenceMissing, OSError, ValueError, KeyError, TypeError, argparse.ArgumentError, SystemExit):
            continue
    # A fresh runtime packet has no checker history yet. Capture-approved test
    # selection, or the actual prior revert-run receipt, starts the independent
    # run without pretending a checker has already executed it.
    selection = packet.get("contract", {}).get("revert_test")
    if selection is None:
        try:
            receipt = validation._receipt(directory, packet.get("proof", {}).get("revert_check"), "revert_test")
            if (receipt.get("base_commit") == packet.get("base_commit") and
                    receipt.get("fix_commit") == packet.get("head_commit") and
                    receipt.get("suite_passed") is True and receipt.get("clean_candidate_before") is True):
                selection = receipt.get("execution_config")
        except (validation.EvidenceMissing, OSError, ValueError, KeyError, TypeError):
            pass
    if selection is not None:
        try:
            command, named = selection["command"], selection["named"]
            tokens = shlex.split(command)
            if (not tokens or tokens.count("{tests}") != 1 or tokens[0] == "{tests}" or
                    not isinstance(named, list) or not named or
                    not all(isinstance(name, str) and "::" in name and not name.startswith("-") for name in named)):
                return {}
            replay["tests"] = {"command": command, "named": list(named)}
            if selection.get("import_regex") is not None:
                re.compile(selection["import_regex"])
                replay["tests"]["import_regex"] = selection["import_regex"]
        except (ValueError, KeyError, TypeError, AttributeError, re.error):
            return {}
    replay["read_urls"] = dict(packet.get("contract", {}).get("environment_read_urls") or {})
    if replay.get("repo") or "tests" in replay:
        try:
            replay["repo"] = _trusted_repository(packet)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return {}
    return replay


def _script(script, arguments, timeout, *, directory=None, packet=None, gate=None):
    try:
        result = subprocess.run(
            [sys.executable, str(SCRIPTS / script), *map(str, arguments)],
            capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=timeout, check=False,
        )
        if directory is not None and packet is not None and gate is not None:
            checker = packet["checker"]
            reference = validation.record_checker_run(
                directory, shlex.join([sys.executable, str(SCRIPTS / script), *map(str, arguments)]),
                result, checker["session_id"],
            )
            checker.setdefault("runs", {})[gate] = reference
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
    if packet["contract"]["defect"] and not packet["contract"]["read_only"]:
        reproduced = _reproduce(directory, packet, replay)
        if reproduced != "pass":
            return reproduced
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
    return _script("enforce_3_revert_test.py", args, 1200, directory=directory, packet=packet, gate="G2")


def _overlay_working_files(repo, root, files, deadline):
    """Apply only the verified content and modes to a private checkout archive."""
    available = MAX_REPLAY_BYTES
    repo, root = Path(repo).resolve(), root.resolve()
    for name, evidence in files.items():
        relative = Path(name)
        source, destination = repo / relative, root / relative
        if (not relative.parts or relative.is_absolute() or ".." in relative.parts
                or source.parent.resolve() != source.parent
                or destination.parent.resolve() != destination.parent
                or destination.is_symlink() or time.monotonic() >= deadline):
            raise OSError("The working candidate has an unsafe path or exceeded its replay bound.")
        digest, mode = evidence["sha256"], evidence["mode"]
        if digest is None:
            if source.exists() or source.is_symlink() or not destination.is_file():
                raise OSError("The working candidate deletion could not be reproduced.")
            destination.unlink()
            continue
        try:
            descriptor = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError as exc:
            raise OSError("The working candidate file is no longer readable.") from exc
        with os.fdopen(descriptor, "rb") as stream:
            observed = os.fstat(stream.fileno())
            if (not stat.S_ISREG(observed.st_mode) or observed.st_mode != mode
                    or stat.S_IMODE(mode) & 0o7000 or observed.st_size > available):
                raise OSError("The working candidate mode or size changed.")
            data = stream.read(observed.st_size + 1)
        if len(data) != observed.st_size or hashlib.sha256(data).hexdigest() != digest:
            raise OSError("The working candidate content changed.")
        available -= len(data)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
        destination.chmod(stat.S_IMODE(mode))


def _run_archived(repo, commit, command_text, root, temp, deadline, environment, environment_kind, *, working_files=None):
    from scripts.enforce_3_revert_test import isolated_run

    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise OSError("Archived criterion execution is unavailable or exceeded its bound.")
    with TemporaryFile(dir=temp) as archive:
        subprocess.run(["git", "-C", repo, "archive", "--format=tar", commit],
                       stdout=archive, stderr=subprocess.DEVNULL, check=True, timeout=min(90, remaining))
        if archive.tell() > MAX_REPLAY_BYTES:
            raise OSError("Archived criterion execution is unavailable or exceeded its bound.")
        archive.seek(0)
        with tarfile.open(fileobj=archive, mode="r|") as contents:
            total, members = 0, 0
            for member in contents:
                total += member.size
                members += 1
                if time.monotonic() >= deadline or total > MAX_REPLAY_BYTES or members > 100000:
                    raise OSError("Archived criterion execution is unavailable or exceeded its bound.")
                contents.extract(member, root, filter="data")
    if working_files is not None:
        _overlay_working_files(repo, root, working_files, deadline)
    argv = shlex.split(command_text)
    checkout = root.resolve()
    cwd = checkout
    if argv and argv[0] == "cd":
        if len(argv) < 4 or argv[2] != "&&" or Path(argv[1]).is_absolute():
            raise OSError("Replay requires a relative archived working directory followed by one command.")
        cwd = (checkout / argv[1]).resolve()
        if not cwd.is_relative_to(checkout) or not cwd.is_dir():
            raise OSError("The replay working directory is outside or missing from the archived checkout.")
        argv = argv[3:]
    started = datetime.now(timezone.utc).isoformat()
    configuration = {}
    for file in root.rglob("*"):
        if time.monotonic() >= deadline:
            raise OSError("Archived criterion execution is unavailable or exceeded its bound.")
        if (file.is_file() and file.resolve().is_relative_to(root) and
                (file.name in {"manage.py", "pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini"}
                 or file.name.startswith(("settings", ".env", "compose", "docker-compose")))):
            if file.stat().st_size > 2 * 1024 * 1024:
                raise OSError("Archived criterion execution is unavailable or exceeded its bound.")
            configuration[str(file.relative_to(root))] = hashlib.sha256(file.read_bytes()).hexdigest()
    try:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise OSError("Archived criterion execution is unavailable or exceeded its bound.")
        run = isolated_run(argv, cwd, root.parent, timeout=remaining, capture=True)
    except (OSError, subprocess.SubprocessError):
        raise OSError("Archived criterion execution is unavailable or exceeded its bound.")
    return {"check": "reproduction_replay", "commit": commit, "head_commit": commit,
            "environment": environment, "environment_kind": environment_kind,
            "command": command_text, "working_directory": str(cwd.relative_to(checkout)), "exit_code": run.returncode,
            "started_at_utc": started, "completed_at_utc": datetime.now(timezone.utc).isoformat(),
            "configuration_sha256": configuration, "confinement": "os_scratch_only",
            "environment_source": "captured_contract", "stdout": run.stdout, "stderr": run.stderr,
            "result": "pass" if run.returncode == 0 else "fail" if run.returncode == 1 else "blocked"}


def _reproduce(directory, packet, replay):
    """Replay the identical reproduction against archived base/fix in OS confinement."""
    from distr.core.secret_redaction import redact_stop_report

    proof = packet["proof"]
    before, after = proof["before_reproduction"], proof["after_reproduction"]
    command = shlex.split(before["command"])
    if not command or before["command"] != after["command"]:
        return "fail"
    criteria = packet["contract"]["criteria"]
    if before["command"] not in {row["command"] for row in criteria.values()}:
        return "fail"
    results = []
    deadline = time.monotonic() + 900
    with TemporaryDirectory(prefix="decisions-reproduction-") as temporary:
        temp = Path(temporary).resolve()
        for label, commit in (("before", packet["base_commit"]), ("after", packet["head_commit"])):
            root = temp / label / "repo"
            root.mkdir(parents=True)
            evidence = _run_archived(replay["repo"], commit, before["command"], root, temp, deadline,
                                     before["environment"], before["environment_kind"])
            # Replay only writes to the temporary review packet, never historical client evidence.
            raw = json.dumps(redact_stop_report(evidence)).encode()
            name = f"replay-reproduction-{label}-{hashlib.sha256(raw).hexdigest()}.json"
            path = directory / name
            with path.open("xb") as output:
                output.write(raw)
            proof.setdefault("reproduction_replay", {})[label] = {"file": name, "sha256": hashlib.sha256(raw).hexdigest()}
            results.append(evidence["exit_code"])
    return "pass" if results == [1, 0] else "blocked" if any(code not in (0, 1) for code in results) else "fail"


def _criteria(directory, packet, replay, *, working_files=None):
    """Independently execute every captured acceptance command against the candidate."""
    from distr.core.secret_redaction import redact_stop_report

    criteria = packet["contract"]["criteria"]
    if not criteria:
        return "blocked"
    deadline = time.monotonic() + 900
    results = []
    with TemporaryDirectory(prefix="decisions-criteria-") as temporary:
        temp = Path(temporary).resolve()
        for index, (criterion_id, criterion) in enumerate(criteria.items()):
            command = criterion.get("command")
            if not isinstance(command, str) or not shlex.split(command):
                return "blocked"
            environments = packet["contract"]["environments"]
            environment = criterion.get("environment") or (environments[0] if len(environments) == 1 else None)
            kind = criterion.get("environment_kind") or environment
            if environment not in environments or kind not in {"dev", "staging", "local", "scratch"}:
                return "blocked"
            root = temp / str(index) / "repo"
            root.mkdir(parents=True)
            overlay = {"working_files": working_files} if working_files is not None else {}
            outcome = _run_archived(replay["repo"], packet["head_commit"], command, root, temp, deadline,
                                    environment, kind, **overlay)
            if working_files is not None:
                outcome["candidate_manifest_sha256"] = packet["proof"]["working_candidate"]["sha256"]
            outcome.update(check="criterion", criterion_id=str(criterion_id),
                           timestamp_utc=outcome["completed_at_utc"])
            raw = json.dumps(redact_stop_report(outcome)).encode()
            digest = hashlib.sha256(raw).hexdigest()
            name = f"replay-criterion-{index}-{digest}.json"
            with (directory / name).open("xb") as output:
                output.write(raw)
            packet["proof"].setdefault("criteria_replay", {})[str(criterion_id)] = {"file": name, "sha256": digest}
            results.append(outcome["result"])
    return "blocked" if "blocked" in results else "fail" if "fail" in results else "pass"


def _g3(directory, packet, replay):
    validation._g3(directory, packet)
    contract = packet["contract"]
    if contract["read_only"]:
        return "skipped"
    repo, fix = replay["repo"], packet["head_commit"]
    ancestry = _script("enforce_1_ancestry.py", [repo, fix], 150, directory=directory, packet=packet, gate="G3")
    if ancestry != "pass":
        return ancestry
    for environment in contract["land_on"]:
        endpoint = contract.get("environment_read_urls", {}).get(environment)
        if (not isinstance(endpoint, str) or not endpoint or
                replay.get("read_urls", {}).get(environment) != endpoint):
            return "blocked"
        result = _script(
            "enforce_4_live_deploy.py",
            [repo, environment, "--url", endpoint, "--fix-commit", fix, "--accept-descendant"],
            150, directory=directory, packet=packet, gate="G3",
        )
        if result != "pass":
            return result
    return "pass"


def _g4(directory, packet, replay):
    report = packet["report"]
    validation._artifact(directory, report["artifact"])
    files = validation._claims_inputs(directory, packet)
    paths = [files[item] or "-" for item in ("claims", "ancestry", "deploy", "run")]
    if packet["contract"]["read_only"]:
        paths.append("--read-only")
    result = _script("enforce_5_claims.py", paths, 30, directory=directory, packet=packet, gate="G4")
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
    results = []
    for ticket, ref in tickets.items():
        directory = validation.ticket_evidence_dir(ticket)
        packet = _read_ticket(directory, ticket)
        checker = packet.get("checker")
        checker = checker if isinstance(checker, dict) else {}
        provider = "owner" if checker.get("kind") == "owner" else checker.get("provider")
        provider = provider if isinstance(provider, str) and provider in CHECKERS else "unattributed"
        replay = _replay_config(directory, packet)
        prior = validation.inspect_ticket_validation(ticket) or {}
        accepted_gate = (prior.get("acceptance") or {}).get("gate")
        cited = checker.get("citations")
        cited = cited if isinstance(cited, dict) else {}
        with TemporaryDirectory(prefix="decisions-gate-review-") as temporary:
            replay_directory = Path(temporary).resolve() / "evidence"
            if directory.is_dir():
                shutil.copytree(directory, replay_directory, symlinks=True)
            for gate, check in zip(GATES, (_g2, _g3, _g4), strict=True):
                result = _evaluate(check, replay_directory, packet, replay)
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
