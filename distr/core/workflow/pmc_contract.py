"""PMC build safety at the execution and native editing boundaries."""

import ast
import hashlib
import os
from pathlib import Path
import re
import subprocess


def _source_ast(path):
    try:
        return ast.parse(path.read_text())
    except (SyntaxError, UnicodeError, OSError):
        raise ValueError("PMC preflight: safety source cannot be parsed; source contents are withheld.") from None


def _boolean_setting(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, bool):
        return node.value
    # Resolve supported environment defaults from this launch, without executing client code.
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in {"getenv", "get"}:
        owner = ast.unparse(node.func.value)
        if owner in {"os", "os.environ"} and len(node.args) == 2 and all(isinstance(arg, ast.Constant) for arg in node.args):
            value = os.environ.get(node.args[0].value, node.args[1].value)
            if value in (True, "true", "True", "1"):
                return True
            if value in (False, "false", "False", "0"):
                return False
    raise ValueError("PMC preflight: safety settings are dynamic or unsupported; verified runtime settings are required.")


def runtime_provenance(root):
    """Record source provenance and enforce the capability sandbox without executing client code."""
    root = Path(root).resolve()
    webapp = root / "backend" / "webapp" if (root / "backend" / "webapp" / "manage.py").is_file() else root
    manage = webapp / "manage.py"
    if not manage.is_file():
        raise ValueError("PMC preflight: manage.py is missing; verified runtime settings are required.")
    tree = _source_ast(manage)
    # The current PMC stores billing mode in its database. Native builds have no
    # database, shell or network capability, so never claim that global DB mode was read.
    api = webapp / "api_access" / "v1.py"
    billing = webapp / "billing" / "models.py"
    if api.is_file() and billing.is_file():
        auto_submit = [value for node in ast.walk(_source_ast(api)) if isinstance(node, ast.Dict)
                       for key, value in zip(node.keys, node.values)
                       if isinstance(key, ast.Constant) and key.value == "auto_submit"]
        if not auto_submit or any(not isinstance(value, ast.Constant) or value.value is not False for value in auto_submit):
            raise ValueError("PMC preflight: actual API source must keep eNOAD auto-submit off.")
        sources = [manage, api, billing]
        sources.extend(path for path in (webapp / "core").glob("settings*.py") if path.is_file())
        sandbox = {"payfast_policy": "no_integration_execution", "payfast_global_mode": "not_queried",
                   "shell": False, "database": False, "network": False}
    else:
        sources = [manage]
        sandbox = None
    modules = [node.args[1].value for node in ast.walk(tree)
               if isinstance(node, ast.Call) and ast.unparse(node.func) == "os.environ.setdefault"
               and len(node.args) == 2 and all(isinstance(arg, ast.Constant) for arg in node.args)
               and node.args[0].value == "DJANGO_SETTINGS_MODULE"]
    module = os.environ.get("DJANGO_SETTINGS_MODULE") or (modules[0] if len(set(modules)) == 1 else "")
    if sandbox is None and (not isinstance(module, str) or not re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", module)):
        raise ValueError("PMC preflight: the active Django settings module cannot be verified.")
    settings = (webapp / (module.replace(".", "/") + ".py")).resolve()
    if sandbox is None and (root not in settings.parents or not settings.is_file()):
        raise ValueError("PMC preflight: the active Django settings module is outside the local repository or missing.")
    values = {}
    settings_tree = _source_ast(settings) if sandbox is None else ast.Module(body=[], type_ignores=[])
    direct_targets = {id(target) for statement in settings_tree.body if isinstance(statement, ast.Assign)
                      for target in statement.targets if isinstance(target, ast.Name)}
    for node in ast.walk(settings_tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)) and node.id in {"PAYFAST_SANDBOX", "ENOAD_AUTO_SUBMIT"} and id(node) not in direct_targets:
            raise ValueError("PMC preflight: conditional safety settings require verified runtime settings.")
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {"exec", "eval", "globals", "locals"}:
            raise ValueError("PMC preflight: dynamic settings require verified runtime settings.")
    for statement in settings_tree.body:
        if isinstance(statement, ast.Assign):
            for target in statement.targets:
                if isinstance(target, ast.Name) and target.id in {"PAYFAST_SANDBOX", "ENOAD_AUTO_SUBMIT"}:
                    values[target.id] = _boolean_setting(statement.value)
    if sandbox is None and values != {"PAYFAST_SANDBOX": True, "ENOAD_AUTO_SUBMIT": False}:
        raise ValueError("PMC preflight: actual settings must prove PayFast sandbox and eNOAD auto-submit off.")
    standard = next((path for path in (root / "DESIGN_STANDARD.md", root / "docs" / "DESIGN_STANDARD.md") if path.is_file()), None)
    if standard is None or root not in standard.resolve().parents:
        raise ValueError("PMC preflight: repository DESIGN_STANDARD reference is missing.")
    sections = {int(value) for value in re.findall(r"^\s*#+\s*(?:Section\s+)?([1-9])(?:[.) :]|$)", standard.read_text(), re.M | re.I)}
    if sections != set(range(1, 10)):
        raise ValueError("PMC preflight: actual DESIGN_STANDARD must contain sections 1-9.")
    if sandbox is None:
        sources.append(settings)
    sources.append(standard)
    if any(root not in path.resolve().parents for path in sources):
        raise ValueError("PMC preflight: safety references must stay inside the repository.")
    return {"enoad_auto_submit": False,
            **({"capability_sandbox": sandbox} if sandbox else {"payfast_sandbox": True}),
            "files": [{"path": str(path.relative_to(root)), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
                      for path in sources]}


def high_risk_path(path):
    return bool(re.search(r"(?:^|/)(?:settings(?:/|\.)|config(?:/|\.)|migrations/|auth(?:entication)?(?:/|\.)|payments?(?:/|\.)|billing/|port_control/|api_access/|manage\.py$)|payfast|enoad|(?:^|/)base\.html$", str(path), re.I))


def is_pmc_project(name="", folder=""):
    return bool(re.search(r"\bpmc\b|plan[ _-]*my[ _-]*chart(?:er)?", f"{name} {folder}", re.I))


def _git(root, *args):
    result = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, timeout=10)
    if result.returncode:
        raise ValueError("PMC preflight: repository state could not be verified.")
    return result.stdout.strip()


def validate_preflight(root, record, *, allow_dirty=False, allowed_paths=None):
    """Verify supplied settings and file receipts before allowing a build to edit."""
    root = Path(root).resolve()
    if not isinstance(record, dict):
        raise ValueError("PMC preflight missing: record PayFast sandbox, eNOAD auto-submit off, DESIGN_STANDARD 1-9 and file hashes.")
    if record.get("payfast_sandbox") is not True or record.get("enoad_auto_submit") is not False:
        raise ValueError("PMC preflight: PayFast must use sandbox and eNOAD auto-submit must be off.")
    if set(record.get("design_standard_sections") or []) != set(range(1, 10)):
        raise ValueError("PMC preflight: reference DESIGN_STANDARD sections 1-9.")
    if record.get("database_backups") is not False:
        raise ValueError("PMC preflight: PMC database backups are prohibited.")
    provenance = runtime_provenance(root)
    record["runtime_provenance"] = provenance
    if not allow_dirty and _git(root, "status", "--porcelain"):
        raise ValueError("PMC preflight: the existing checkout has uncommitted changes. Resume once it is clean.")
    files = record.get("files")
    if not isinstance(files, list) or not files:
        raise ValueError("PMC preflight: record every planned file and its pre-edit SHA-256.")
    from distr.core.kanban.ticket_context_notes import path_is_in_ticket_scope

    for item in files:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not item["path"].strip():
            raise ValueError("PMC preflight: invalid file receipt.")
        declared_path = root / item["path"]
        path = declared_path.resolve()
        if root not in path.parents:
            raise ValueError("PMC preflight: out-of-repository edits are not allowed.")
        if declared_path != path:
            raise ValueError("PMC preflight: each file receipt must name the real repository path.")
        relative_path = path.relative_to(root).as_posix()
        if allowed_paths is not None and not path_is_in_ticket_scope(relative_path, allowed_paths):
            raise ValueError("PMC preflight: a file receipt is outside the ticket's allowed paths.")
        actual = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None
        if item.get("sha256") != actual or "sha256" not in item:
            raise ValueError("PMC preflight: file changed since its recorded hash check.")
        tracked = subprocess.run(["git", "-C", str(root), "ls-files", "--error-unmatch", "--", relative_path],
                                 capture_output=True, timeout=10).returncode == 0
        if path.exists() and (not tracked or high_risk_path(relative_path) or item.get("high_risk") is True or record.get("high_risk") is True):
            backup = Path(item.get("backup") or "")
            if not backup.is_file() or hashlib.sha256(backup.read_bytes()).hexdigest() != actual:
                raise ValueError("PMC preflight: an untracked or high-risk file needs a matching pre-edit backup.")
        item["path"] = relative_path
    return record


def ticket_preflight(db, ticket_id, root):
    from distr.core.db.kanban import KanbanTicket
    from distr.core.kanban.ticket_context_notes import structured_ticket_notes

    ticket = db.get(KanbanTicket, ticket_id) if ticket_id else None
    notes = structured_ticket_notes(ticket.context_notes) if ticket else None
    record = (notes or {}).get("pmc_preflight")
    if not isinstance(record, dict):
        return validate_preflight(root, record)
    contract = (notes or {}).get("contract")
    allowed_paths = None
    if isinstance(contract, dict) and "allowed_paths" in contract:
        declared = contract["allowed_paths"]
        allowed_paths = declared if isinstance(declared, list) and all(
            isinstance(rule, str) and rule.strip() for rule in declared
        ) else []
    return validate_preflight(execution_root(root, record), record, allowed_paths=allowed_paths)


def execution_root(root, record):
    """Use a supplied clean worktree when the client checkout has other edits."""
    root = Path(root).resolve()
    worktree = (record or {}).get("worktree_root")
    if worktree:
        worktree = Path(worktree).resolve()
        original_common = (root / _git(root, "rev-parse", "--git-common-dir")).resolve()
        worktree_common = (worktree / _git(worktree, "rev-parse", "--git-common-dir")).resolve()
        if worktree == root or original_common != worktree_common:
            raise ValueError("PMC preflight: isolated worktree must belong to the client repository.")
        return worktree
    return root


def require_single_execution(db, ticket, project_id, *, local_verification=False):
    """Check PMC worker concurrency and the legacy blueprint pilot gates."""
    from distr.core.db.kanban import ProjectExecutionSession

    active = db.query(ProjectExecutionSession.id).filter(
        ProjectExecutionSession.project_id == project_id,
        ProjectExecutionSession.ticket_id != ticket.id,
        ProjectExecutionSession.status.in_(("initializing", "queued", "running", "waiting", "paused")),
        ProjectExecutionSession.completed_at.is_(None),
    ).first()
    if active:
        return "PMC build already has an active ticket execution; finish or stop it before starting another."
    if local_verification:
        return None
    return _blueprint_pilot_blocker(db, ticket, project_id)


def _blueprint_pilot_blocker(db, ticket, project_id):
    from distr.core.db.kanban import KanbanBoard, KanbanLane, KanbanTicket
    from distr.core.kanban.lane_history import is_complete_lane_name

    prefix = "pmc-blueprint:"
    identity = ticket.source_external_id or ""
    if not identity.startswith(prefix) or identity == prefix + "base-template":
        return None

    post_pilot = identity not in {prefix + "about", prefix + "features"}
    required = ["base-template"]
    if post_pilot:
        required.extend(("about", "features"))
    lane = db.get(KanbanLane, ticket.lane_id)
    board = db.get(KanbanBoard, lane.board_id) if lane else None
    if board is None:
        return "Booking blueprint cannot start without its pilot board."

    identities = {prefix + key: key for key in required}
    rows = db.query(KanbanTicket, KanbanLane.name).join(
        KanbanLane, KanbanLane.id == KanbanTicket.lane_id,
    ).filter(KanbanLane.board_id == board.id, KanbanTicket.source_external_id.in_(identities)).all()
    pilot_ids = set()
    for source, key in identities.items():
        matches = [(card, name) for card, name in rows if card.source_external_id == source]
        if len(matches) != 1:
            return f"Booking blueprint requires exactly one {key} pilot ticket on this board."
        pilot, name = matches[0]
        if (pilot.linked_project_id or board.default_project_id) != project_id or pilot.merged_into_ticket_id:
            return f"Booking blueprint pilot ticket #{pilot.id} no longer matches this project."
        if not is_complete_lane_name(name):
            return f"Booking blueprint is waiting for pilot ticket #{pilot.id} ({key}) to reach accepted Complete."
        pilot_ids.add(pilot.id)
    if post_pilot:
        return _blueprint_report_blocker(db, board, project_id, pilot_ids)
    return None


def _blueprint_report_blocker(db, board, project_id, pilot_ids):
    from distr.core.db.kanban import KanbanLane, KanbanTicket, KanbanTicketFile
    from distr.core.kanban.ticket_context_notes import structured_ticket_notes

    programs = db.query(KanbanTicket).join(KanbanLane, KanbanLane.id == KanbanTicket.lane_id).filter(
        KanbanLane.board_id == board.id,
        KanbanTicket.source_external_id == "pmc-blueprint-program",
        KanbanTicket.merged_into_ticket_id.is_(None),
    ).all()
    if len(programs) != 1 or (programs[0].linked_project_id or board.default_project_id) != project_id:
        return "Booking blueprint needs its program ticket on this board to record the build pilot report."

    program = programs[0]
    pending = f"Booking blueprint is waiting for the build pilot report on program ticket #{program.id}."
    report = (structured_ticket_notes(program.context_notes) or {}).get("build_pilot_report")
    if not isinstance(report, dict):
        return pending
    ids, attachment_id = report.get("pilot_ticket_ids"), report.get("attachment_id")
    if (not isinstance(ids, list) or any(type(value) is not int for value in ids)
            or len(ids) != len(pilot_ids) or set(ids) != pilot_ids or type(attachment_id) is not int):
        return pending
    attachment = db.get(KanbanTicketFile, attachment_id)
    if not attachment or attachment.ticket_id != program.id:
        return pending
    path = Path(attachment.file_path)
    try:
        return None if path.is_file() and path.stat().st_size > 0 else pending
    except OSError:
        return pending
