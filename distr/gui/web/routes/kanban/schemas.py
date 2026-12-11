"""Pydantic request models and sidebar document helpers for kanban routes."""
from typing import Optional, List, Any
from pydantic import BaseModel, Field

class BoardCreate(BaseModel):
    name: str
    description: Optional[str] = ""
    folder_location: Optional[str] = ""
    startup_instructions: Optional[str] = ""
    notes: Optional[str] = ""
    start_time_tracker: bool = True
    board_type: Optional[str] = "website"


class ProjectNotesUpdate(BaseModel):
    notes: str = Field(default="", max_length=20000)

class BoardUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    default_workflow_id: Optional[int] = None
    default_project_id: Optional[int] = None
    default_snippet_id: Optional[int] = None
    default_action_id: Optional[int] = None
    color: Optional[str] = None
    position: Optional[int] = None
    orchestrator_policy: Optional[dict] = None
    folder_location: Optional[str] = None
    startup_instructions: Optional[str] = None
    notes: Optional[str] = None
    start_time_tracker: Optional[bool] = None
    board_type: Optional[str] = None


KANBAN_SIDEBAR_DOCUMENTS_KEY = "kanban_sidebar_documents"


class KanbanDocumentCreate(BaseModel):
    title: Optional[str] = "Untitled"
    content: Optional[str] = ""


class KanbanDocumentUpdate(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None


def _load_kanban_sidebar_documents() -> list:
    from distr.core.kanban.board_notes import load_board_notes

    return load_board_notes()


def _save_kanban_sidebar_documents(docs: list) -> None:
    from distr.core.kanban.board_notes import save_board_notes

    save_board_notes(docs)


class TicketCreate(BaseModel):
    lane_id: int
    title: str
    description: Optional[str] = ""
    priority: Optional[str] = "medium"
    complexity: Optional[str] = None
    source_chat_id: Optional[int] = None
    source_provider: Optional[str] = None
    source_external_id: Optional[str] = None
    source_thread_id: Optional[str] = None
    source_contact: Optional[str] = None
    source_url: Optional[str] = None
    source_label: Optional[str] = None
    context_notes: Optional[str] = None

class TicketUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    priority: Optional[str] = None
    complexity: Optional[str] = None
    lane_id: Optional[int] = None
    position: Optional[int] = None
    linked_workflow_id: Optional[int] = None
    workflow_queue_position: Optional[int] = None
    linked_project_id: Optional[int] = None
    linked_snippet_id: Optional[int] = None
    linked_action_id: Optional[int] = None
    time_estimate: Optional[str] = None
    time_spent: Optional[str] = None
    source_chat_id: Optional[int] = None
    source_provider: Optional[str] = None
    source_external_id: Optional[str] = None
    source_thread_id: Optional[str] = None
    source_contact: Optional[str] = None
    source_url: Optional[str] = None
    source_label: Optional[str] = None
    context_notes: Optional[str] = None

class TicketMove(BaseModel):
    lane_id: int
    position: int
    reason: str = Field(default="", max_length=120)


class WorkflowTicketReorder(BaseModel):
    ticket_ids: List[int]

class LinkCreate(BaseModel):
    title: str
    url: str

class TodoCreate(BaseModel):
    text: str

class TodoUpdate(BaseModel):
    text: Optional[str] = None
    done: Optional[bool] = None

class CopyToBoard(BaseModel):
    board_id: int
    lane_id: Optional[int] = None
    title: str
    description: Optional[str] = ""
    priority: Optional[str] = "medium"
    external_source: Optional[str] = None
    external_id: Optional[str] = None
    external_url: Optional[str] = None
    time_estimate: Optional[str] = None
    time_spent: Optional[str] = None
    complexity: Optional[str] = None


class LaneTicketCopyItem(BaseModel):
    title: str
    description: Optional[str] = ""
    priority: Optional[str] = "medium"
    external_source: Optional[str] = None
    external_id: Optional[str] = None
    external_url: Optional[str] = None
    time_estimate: Optional[str] = None
    time_spent: Optional[str] = None
    complexity: Optional[str] = None
    media: Optional[List[dict]] = None
    todos: Optional[List[dict]] = None


class BulkCopyLaneToBoard(BaseModel):
    board_id: int
    lane_id: int
    linked_project_id: Optional[int] = None
    linked_workflow_id: Optional[int] = None
    tickets: List[LaneTicketCopyItem] = Field(default_factory=list)


class ExternalBoardRegister(BaseModel):
    name: Optional[str] = None
    default_project_id: Optional[int] = None
    default_workflow_id: Optional[int] = None
    color: Optional[str] = None


class CopyExternalTicket(BaseModel):
    board_id: int
    lane_id: Optional[int] = None
    title: str
    description: Optional[str] = ""
    priority: Optional[str] = "medium"
    external_source: Optional[str] = None
    external_id: Optional[str] = None
    external_url: Optional[str] = None
    time_estimate: Optional[str] = None
    time_spent: Optional[str] = None
    complexity: Optional[str] = None
    auto_send_to_project: Optional[bool] = False
    auto_send_to_cli: Optional[bool] = False
    auto_send_to_workflow: Optional[bool] = False
    source_chat_id: Optional[int] = None
    # When copying from Trello/Jira, the destination board may be a plain local board while
    # the project link lives on the external board config — set this to attach + .tickets export.
    linked_project_id: Optional[int] = None
    linked_workflow_id: Optional[int] = None
    media: Optional[List[dict]] = None
    todos: Optional[List[dict]] = None


class SendToWorkflowRequest(BaseModel):
    workflow_id: Optional[int] = None


class SpawnWorkflowForTicketRequest(BaseModel):
    preset_slug: Optional[str] = None
    workflow_name: Optional[str] = None
    start_run: bool = True
    skip_human_checkpoints: bool = False
    force: bool = False
    link_board_default: bool = False
    steps: Optional[list[dict[str, Any]]] = None
    workflow_input: Optional[dict[str, Any]] = None


class SendToCliRequest(BaseModel):
    workflow_id: Optional[int] = None
    backend_id: Optional[str] = None
    model: Optional[str] = None
    model_provider: Optional[str] = None
    instruction: Optional[str] = None
    codex_reasoning_effort: Optional[str] = None
    codex_service_tier: Optional[str] = None


class TicketTimeSpentAddRequest(BaseModel):
    seconds: int
    source: Optional[str] = None


class ExternalTicketCreate(BaseModel):
    title: str
    description: Optional[str] = ""
    lane_id: Optional[str] = None
    priority: Optional[str] = "medium"


class ExternalTicketUpdate(BaseModel):
    """Update fields on an existing Trello card or Jira issue."""

    ticket_id: str = Field(..., description="Trello card id or Jira issue key")
    title: str
    description: Optional[str] = ""
    priority: Optional[str] = None


class ExternalBoardMoveTicket(BaseModel):
    """Move a Trello card or Jira issue to another list/column on the same board."""

    ticket_id: str = Field(..., description="Trello card id or Jira issue key")
    target_lane_id: str = Field(..., description="Trello list id or Jira board column name")
    position: int = Field(0, ge=0, description="0-based index within the target lane")


class TicketThreadDraftRequest(BaseModel):
    provider: str
    board_id: str
    ticket_id: str
    project_id: Optional[int] = None


class EngageOrchestratorRequest(BaseModel):
    chat_id: int
    ticket: dict
    is_local: bool = True
    board_id: Optional[int] = None
    local_board_id: Optional[int] = None
    source: str = "database"
    board_name: str = ""

