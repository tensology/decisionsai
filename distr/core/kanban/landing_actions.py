"""Authenticate live actions from actual workflow starts and persisted owner approvals."""
import hashlib
import json
from datetime import datetime, timezone

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from distr.core.db import Chat, get_session
from distr.core.db.kanban import KanbanTicket
from distr.core.db.orchestrator import OrchestratorEvent
from distr.core.db.workflow import AutoWorkflowRun, AutoWorkflowStep, AutoWorkflowStepResult
from .validation import EvidenceMissing, _require, _words


STEP_FIELDS = ("action_type", "step_type", "instruction", "config", "validation_type",
               "validation_prompt", "on_pass_step_id", "on_fail_step_id")


def step_input_digest(step):
    values = {key: getattr(step, key) for key in STEP_FIELDS if hasattr(step, key)}
    return hashlib.sha256(json.dumps(values, sort_keys=True, default=str).encode()).hexdigest()


def _utc(value):
    if not isinstance(value, datetime):
        raise EvidenceMissing("The actual live-action or approval timestamp is unavailable.")
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def has_approved_live_step(db, run, step_data):
    """A saved approved-step number cannot authorize a changed live action."""
    action = step_data.get("config", {}).get("live_action")
    if not isinstance(action, dict) or action.get("action") not in {"deploy", "restart"}:
        return False
    from .validation import _commit
    if not _words(action.get("environment")) or not _commit(action.get("head_commit")):
        return False
    step = db.get(AutoWorkflowStep, step_data["id"])
    if (step is None or step_input_digest(step) != step_data.get("step_input_sha256") or
            json.loads(step.config or "{}").get("live_action") != action):
        return False
    project_id = json.loads(run.run_data or "{}").get("project_id")
    try:
        approved = db.execute(text(
            "SELECT scope_json,resolver_id,response_source FROM workflow_interactions "
            "WHERE run_id=:run AND step_id=:step AND kind='pre_execution_approval' "
            "AND status IN ('resolving','resolved') AND resolved_action='approve'"),
            {"run": run.id, "step": step_data["id"]}).mappings().all()
    except SQLAlchemyError:
        approved = []
    for item in approved:
        saved = json.loads(item["scope_json"] or "{}")
        owner, checkpoint = saved.get("owner", {}), saved.get("checkpoint", {})
        if (_words(item["resolver_id"]) and item["response_source"] in
                {"ui", "web", "desktop", "telegram", "telegram_callback", "cli"} and
                owner.get("id") == run.id and owner.get("ticket_id") == run.ticket_id and
                owner.get("board_id") == run.board_id and project_id is not None and
                project_id in {owner.get("root_project_id"), owner.get("context", {}).get("project_id")} and
                checkpoint.get("step_id") == step_data["id"] and
                checkpoint.get("step_input") == step_data.get("step_input_sha256")):
            return True
    identity = action.get("owner_turn_id")
    ticket = db.get(KanbanTicket, run.ticket_id)
    turn = db.get(Chat, identity) if type(identity) is int else None
    return bool(ticket is not None and turn is not None and not turn.is_hidden and
                turn.parent_id == ticket.source_chat_id and
                turn.input == (f"{action['action'].capitalize()} ticket #{run.ticket_id} to "
                               f"{action['environment']} at {action['head_commit']}"))


def authenticate_actions(directory, packet):
    environments = packet["contract"]["land_on"]
    if not environments:
        return
    references = packet["landed"].get("actions")
    if not isinstance(references, list) or not references:
        raise EvidenceMissing("Each landed environment needs its actual approved deployment action record.")
    _require(all(isinstance(item, dict) and type(item.get("event_id")) is int for item in references),
             "Live actions require actual persisted workflow event identities.")
    supplied = {item["event_id"]: item for item in references}
    _require(len(supplied) == len(references), "A live-action event was listed more than once.")
    with get_session() as db:
        ticket = db.get(KanbanTicket, packet["ticket_id"])
        _require(ticket is not None, "The live-action ticket no longer exists.")
        observed, deployed = set(), set()
        for event in db.query(OrchestratorEvent).filter_by(ticket_id=packet["ticket_id"], source="workflow"):
            payload = json.loads(event.payload or "{}")
            action = payload.get("live_action")
            subtype = payload.get("orchestration", {}).get("subtype")
            if not isinstance(action, dict) or action.get("head_commit") != packet["head_commit"]:
                continue
            if subtype != "workflow_step_started":
                continue
            environment, verb = action.get("environment"), action.get("action")
            _require(environment in environments and verb in {"deploy", "restart"},
                     "An actual live action was outside the captured action or environment scope.")
            observed.add(event.id)
            _require(event.id in supplied, "The packet omitted an actual deployment or restart action.")
            reference = supplied[event.id]
            step, run = db.get(AutoWorkflowStep, event.step_id), db.get(AutoWorkflowRun, event.run_id)
            _require(step is not None and run is not None and step.workflow_id == run.workflow_id and
                     run.ticket_id == packet["ticket_id"] and run.board_id == packet["board_id"] and
                     event.project_id == packet["project_id"], "The live-action workflow belongs to another scope.")
            config = json.loads(step.config or "{}")
            digest = step_input_digest(step)
            _require(config.get("live_action") == action and payload.get("step_input_sha256") == digest,
                     "The executed live-action configuration changed after its recorded start.")
            started = _utc(event.created_at)
            interaction_id, owner_turn_id = reference.get("interaction_id"), reference.get("owner_turn_id")
            if type(interaction_id) is int:
                try:
                    interaction = db.execute(text(
                        "SELECT id,run_id,step_id,kind,status,resolved_action,resolved_at,response_source,resolver_id,scope_json "
                        "FROM workflow_interactions WHERE id=:identity"), {"identity": interaction_id}).mappings().first()
                except SQLAlchemyError as exc:
                    raise EvidenceMissing("The persisted live-action approval record is unavailable.") from exc
                _require(interaction is not None and interaction["run_id"] == run.id and interaction["step_id"] == step.id and
                         interaction["kind"] == "pre_execution_approval" and interaction["status"] == "resolved" and
                         interaction["resolved_action"] == "approve" and _words(interaction["resolver_id"]) and
                         interaction["response_source"] in {"ui", "web", "desktop", "telegram", "telegram_callback", "cli"},
                         "The live action lacks an actual resolved owner approval for this step.")
                saved = json.loads(interaction["scope_json"] or "{}")
                owner, checkpoint = saved.get("owner", {}), saved.get("checkpoint", {})
                _require(owner.get("id") == run.id and owner.get("ticket_id") == packet["ticket_id"] and
                         owner.get("board_id") == packet["board_id"] and
                         packet["project_id"] in {owner.get("root_project_id"), owner.get("context", {}).get("project_id")} and
                         checkpoint.get("step_id") == step.id and checkpoint.get("step_input") == digest,
                         "The persisted approval belongs to a different ticket, project or action configuration.")
                approved = datetime.fromtimestamp(interaction["resolved_at"], timezone.utc)
            elif type(owner_turn_id) is int:
                turn = db.get(Chat, owner_turn_id)
                expected = f"{verb.capitalize()} ticket #{packet['ticket_id']} to {environment} at {packet['head_commit']}"
                _require(turn is not None and not turn.is_hidden and turn.parent_id == ticket.source_chat_id and
                         turn.input == expected, "The live action lacks its exact same-ticket owner source turn.")
                approved = _utc(turn.created_date)
            else:
                raise EvidenceMissing("The actual deployment or restart needs its persisted owner approval reference.")
            _require(approved <= started, "The live action started before its owner approved the exact action.")
            result = db.query(AutoWorkflowStepResult).filter_by(run_id=run.id, step_id=step.id, status="passed").order_by(
                AutoWorkflowStepResult.created_at.desc()).first()
            _require(result is not None and _utc(result.created_at) >= started,
                     "The recorded deployment or restart did not finish successfully after its start.")
            from .validation import _receipt
            read = _receipt(directory, packet["landed"]["environment_reads"].get(environment), "live_deploy")
            _require(datetime.fromisoformat(read["read_at_utc"]) >= _utc(result.created_at),
                     "The live state was read before the approved action finished.")
            if verb == "deploy":
                deployed.add(environment)
        _require(observed == set(supplied) and deployed == set(environments),
                 "Every named environment needs an authenticated deployed action; extra event references are forbidden.")
