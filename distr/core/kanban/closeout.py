"""Mandatory independent mechanical replay at the existing lane boundary."""
import hashlib
import json
import shutil
import shlex
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from distr.core.db import get_session
from distr.core.db.kanban import ProjectExecutionSession
from distr.core.db.time import utc_now_naive


def input_digest(packet):
    from .validation import judgment_input

    canonical = judgment_input(packet)
    canonical.pop("independent_mechanical", None)
    canonical.pop("mechanical_checker", None)
    return hashlib.sha256(json.dumps(canonical, sort_keys=True).encode()).hexdigest()


def _bind(directory, packet, execution_id, result):
    raw = json.dumps(result, sort_keys=True).encode()
    digest = hashlib.sha256(raw).hexdigest()
    name = f"independent-mechanical-{execution_id}-{digest}.json"
    file = directory / name
    try:
        with file.open("xb") as output:
            output.write(raw)
    except FileExistsError:
        if file.is_symlink() or file.read_bytes() != raw:
            raise ValueError("The mechanical close-out receipt changed.")
    packet["independent_mechanical"] = {"execution_session_id": execution_id,
                                       "receipt": {"file": name, "sha256": digest}}
    if result.get("checker_identity") and result.get("runs"):
        packet.setdefault("checker", {}).update(session_id=result["checker_identity"], runs=result["runs"])


def rerun_closeout(directory, packet):
    from distr.core.kanban import validation
    from distr.core.mempalace.selfimprove import review_gates

    raw = (directory / "validation.json").read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    canonical_digest = input_digest(packet)
    checker_digest = hashlib.sha256(b"".join(path.read_bytes() for path in sorted([
        Path(__file__), Path(validation.__file__), Path(review_gates.__file__),
        *review_gates.SCRIPTS.glob("enforce_*.py"),
    ]))).hexdigest()
    with get_session() as db:
        runs = db.query(ProjectExecutionSession).filter_by(
            ticket_id=packet["ticket_id"], project_id=packet["project_id"],
            route_type="validation_mechanical", status="completed",
        ).all()
        for row in runs:
            result = json.loads(row.output_packet or "{}")
            if (result.get("input_sha256") == canonical_digest and result.get("checker_sha256") == checker_digest and
                    result.get("gates", {}).get("G1") == result.get("gates", {}).get("G4") == "pass" and
                    all(result.get("gates", {}).get(gate) in {"pass", "skipped"} for gate in ("G2", "G3"))):
                _bind(directory, packet, row.id, result)
                return
        row = ProjectExecutionSession(
            ticket_id=packet["ticket_id"], project_id=packet["project_id"], route_type="validation_mechanical",
            route_backend="script", selected_model="stdlib", origin="canonical_closeout", status="running",
            input_packet=json.dumps({"packet_sha256": digest}),
        )
        db.add(row)
        db.commit()
        execution_id = row.id
    results, process_receipts, reproductions, criteria, error, stopped_at = {}, {}, {}, {}, "", "P0"
    try:
        with TemporaryDirectory(prefix="decisions-independent-closeout-") as temporary:
            scratch = Path(temporary).resolve() / "evidence"
            shutil.copytree(directory, scratch, symlinks=True)
            candidate = json.loads(raw)
            replay = review_gates._replay_config(scratch, candidate)
            candidate.setdefault("checker", {}).update(session_id=f"mechanical-{execution_id}", runs={})
            validation._check_trusted_launch(scratch, candidate)
            validation._check_source_turn(scratch, candidate)
            validation._check_launch(scratch, candidate)
            stopped_at = "G1"
            validation._g1(scratch, candidate)
            literals = scratch / "independent-literals.txt"
            literals.write_text(validation._artifact(scratch, candidate["source"]["quote"]).read_text())
            literal_result = review_gates._script("enforce_2_literals.py", [literals,
                validation._artifact(scratch, candidate["source"]["quote"]), "--transcript",
                validation._artifact(scratch, candidate["source"]["transcript"])], 30,
                directory=scratch, packet=candidate, gate="G1")
            if literal_result != "pass":
                raise validation.ValidationBlocked(f"G1: actual literal replay returned {literal_result}.")
            results["G1"] = "pass"

            def preserve_observations():
                groups = ((candidate.get("proof", {}).get("reproduction_replay", {}), reproductions),
                          (candidate.get("proof", {}).get("criteria_replay", {}), criteria),
                          (candidate.get("checker", {}).get("runs", {}), process_receipts))
                for references, target in groups:
                    for identity, reference in references.items():
                        try:
                            target[identity] = validation._read_json(validation._artifact(scratch, reference))
                        except (OSError, ValueError, TypeError):
                            target[identity] = {"result": "blocked", "error": "The process observation artifact could not be preserved."}

            for gate, check in zip(review_gates.GATES, (review_gates._g2, review_gates._g3, review_gates._g4)):
                stopped_at = gate
                if (gate == "G2" and candidate.get("head_commit") == candidate.get("base_commit")
                        and candidate.get("proof", {}).get("working_candidate")):
                    repository, files = validation._check_working_candidate(scratch, candidate)
                    try:
                        observed = review_gates._criteria(
                            scratch, candidate, {"repo": str(repository)}, working_files=files,
                        )
                    finally:
                        preserve_observations()
                    results[gate] = "blocked"
                    raise validation.ValidationBlocked(
                        f"G2: independent local criteria returned {observed}. "
                        "The uncommitted candidate still needs its formal change and landing evidence."
                    )
                if gate == "G4":
                    try:
                        verified = review_gates._criteria(scratch, candidate, replay)
                    finally:
                        preserve_observations()
                    if verified != "pass":
                        raise validation.ValidationBlocked(f"G4: independent criterion replay returned {verified}.")
                try:
                    result = review_gates._evaluate(check, scratch, candidate, replay)
                finally:
                    preserve_observations()
                results[gate] = result
                if gate == "G3" and result == "skipped":
                    command = [sys.executable, "-I", "-S", "-c",
                        "import json,sys; p=json.load(open(sys.argv[1])); sys.exit(0 if p['contract']['read_only'] and not p['contract']['land_on'] else 1)",
                        str(scratch / "validation.json")]
                    outcome = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
                    candidate["checker"]["runs"][gate] = validation.record_checker_run(
                        scratch, shlex.join(command), outcome, candidate["checker"]["session_id"])
                    preserve_observations()
                if result not in {"pass", "skipped"}:
                    raise validation.ValidationBlocked(f"{gate}: independent mechanical replay returned {result}.")
            if hashlib.sha256((directory / "validation.json").read_bytes()).hexdigest() != digest:
                raise validation.ValidationBlocked("The canonical packet changed during independent replay.")
            runs = candidate["checker"]["runs"]
            for reference in runs.values():
                source = validation._artifact(scratch, reference)
                target = directory / reference["file"]
                try:
                    with target.open("xb") as stream:
                        stream.write(source.read_bytes())
                except FileExistsError:
                    validation._artifact(directory, reference)
    except Exception as exc:
        from distr.core.secret_redaction import redact_stop_report
        error = redact_stop_report(str(exc))
    with get_session() as db:
        row = db.get(ProjectExecutionSession, execution_id)
        row.status = "blocked" if error else "completed"
        row.completed_at = utc_now_naive()
        result = {"packet_sha256": digest, "input_sha256": canonical_digest,
                  "checker_sha256": checker_digest, "gates": results,
                  "process_receipts": process_receipts, "reproductions": reproductions,
                  "criteria": criteria, "error": error, "stopped_at": stopped_at if error else None,
                  "checker_identity": f"mechanical-{execution_id}", "runs": runs if not error else {}}
        row.output_packet = json.dumps(result)
        db.commit()
    if error:
        attempted = dict(packet)
        _bind(directory, attempted, execution_id, result)
        failure = validation.ValidationBlocked(error)
        failure.gate = stopped_at
        failure.execution_session_id = execution_id
        raise failure
    _bind(directory, packet, execution_id, result)
