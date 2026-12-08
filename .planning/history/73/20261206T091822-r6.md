# Product requirements

**Draft from source discovery.** These observations need product review before approval.

## Outcome

Deliver the live journeys for **DecisionsAI** as defined by the current application routes and domain models.

## Users

- Actors and permissions are not established by a route/model scan. Confirm who uses each journey and what they may do.

## Requirements

- FR-001: Support `/actions` (Actions, Pages)
- FR-002: Support `/agents` (Chat, Pages)
- FR-003: Support `/board` (Root, Pages)
- FR-004: Support `/board/test` (Test page, Pages)
- FR-005: Support `/calendar` (Studio, Pages)
- FR-006: Support `/development` (Studio, Pages)
- FR-007: Support `/development/:development_path` (Studio, Pages)
- FR-008: Support `/diagram` (Diagram, Pages)
- FR-009: Support `/docs` (Docs, Pages)
- FR-010: Support `/settings` (Settings, Pages)
- FR-011: Support `/skills` (Skills, Pages)
- FR-012: Support `/snippets` (Snippets, Pages)
- FR-013: Support `/workflows` (Studio, Pages)

## Domain constraints

- Observed `Action` fields include `id`, `title`, `description`, `additional_trigger_words`, `is_instruction`. Confirm their intended constraints before approval.
- Observed `ActionReceipt` fields include `id`, `run_id`, `execution_session_id`, `step_id`, `project_id`. Confirm their intended constraints before approval.
- Observed `AgentConversation` fields include `agent_id`, `chat_id`. Confirm their intended constraints before approval.
- Observed `AutoWorkflow` fields include `id`, `name`, `description`, `status`, `workflow_type`. Confirm their intended constraints before approval.
- Observed `AutoWorkflowRun` fields include `id`, `workflow_id`, `chat_id`, `board_id`, `ticket_id`. Confirm their intended constraints before approval.
- Observed `AutoWorkflowStep` fields include `id`, `workflow_id`, `position`, `name`, `description`. Confirm their intended constraints before approval.
- Observed `AutoWorkflowStepResult` fields include `id`, `step_id`, `run_id`, `agent_response`, `status`. Confirm their intended constraints before approval.
- Observed `AutoWorkflowVariable` fields include `id`, `workflow_id`, `name`, `default_value`, `description`. Confirm their intended constraints before approval.
- Observed `Automation` fields include `id`, `name`, `description`, `status`, `automation_type`. Confirm their intended constraints before approval.
- Observed `AutomationRun` fields include `id`, `automation_id`, `status`, `run_data`, `started_at`. Confirm their intended constraints before approval.
- Observed `BoardColumn` fields include `id`, `project_id`, `name`, `position`, `trello_list_id`. Confirm their intended constraints before approval.
- Observed `BoardTicket` fields include `id`, `column_id`, `title`, `description`, `assignee`. Confirm their intended constraints before approval.
- Observed `Chat` fields include `id`, `parent_id`, `project_id`, `title`, `input`. Confirm their intended constraints before approval.
- Observed `ChatAgent` fields include `id`, `name`, `role`, `skin_name`, `oracle_background`. Confirm their intended constraints before approval.
- Observed `ChatAgentPrefs` fields include `agent_id`, `sort_order`, `is_orchestrator`, `capabilities`. Confirm their intended constraints before approval.
- Observed `ChatGroupMember` fields include `chat_id`, `agent_id`, `position`. Confirm their intended constraints before approval.
- Observed `ChatTurnEvent` fields include `id`, `chat_id`, `turn_id`, `sequence`, `event_id`. Confirm their intended constraints before approval.
- Observed `CustomVoice` fields include `id`, `name`, `provider`, `system_prompt`, `personality`. Confirm their intended constraints before approval.
- Observed `DevApprovalRequest` fields include `id`, `request_id`, `chat_id`, `turn_id`, `tool`. Confirm their intended constraints before approval.
- Observed `DevelopmentCalendarSegment` fields include `entry_id`, `ticket_id`, `project_id`, `batch_key`, `batch_body`. Confirm their intended constraints before approval.

## Open questions

- Which routes are deprecated vs actively used?
