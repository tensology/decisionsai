"""Decisions Trust Kernel: contracts, capabilities, policy and the Execution Gate."""
from .contract import (
    CONTRACT_SCHEMA,
    compile_proposal_contract,
    compile_trust_contract,
    compile_turn_contract,
    compile_workflow_contract,
    normalize_path,
    path_allowed,
    validate_trust_contract,
)
from .capabilities import (
    CapabilityDenied,
    CapabilityToken,
    issue_capability_token,
    require_capability,
)
from .evidence import (
    acceptance_coverage,
    build_evidence_item,
    evidence_from_state,
    evidence_from_verification,
    evidence_summary,
    is_passing_evidence,
)
from .provenance import (
    capture_repo_state,
    cost_snapshot,
    diff_since,
    recon_hit,
    record_recon_hit,
    record_rework,
)
from .receipts import (
    append_receipt,
    ledger_path,
    load_receipts,
    record_chunk_receipt,
    record_turn_receipt,
    record_work_item_receipt,
    verify_receipt_chain,
)
from .sandbox import (
    ContainerSandbox,
    LocalWorktreeSandbox,
    Sandbox,
    SandboxError,
    SandboxExecutionResult,
    SandboxSpec,
    SandboxUnavailable,
    build_container_command,
    container_available,
    create_sandbox,
    select_sandbox_backend,
)
from .deploy import (
    build_deploy_plan,
    execute_deploy,
    rollback_deploy,
    validate_deploy_plan,
)
from .scorecard import build_trust_scorecard, summarize_scorecards
from .policy_packs import apply_project_policy, load_project_policy, save_project_policy
from .audit import export_audit_bundle, receipt_retention_days, signing_key_fingerprint
from .budget import (
    budget_status,
    can_afford,
    commit_budget,
    record_work_item_cost,
    release_budget,
    reserve_budget,
)
from .learning import choose_tier_from_outcomes, outcome_stats, outcome_routing_enabled
from .repair import prepare_repair_retry, repair_defects, repair_prompt
from .evals import run_continuous_evals, shadow_replay
from .context import (
    capability_context,
    enforce_active_capability,
    get_current_capability_token,
    require_active_capability,
    tool_capability_error,
)
from .secrets import SecretLease, get_secret, issue_secret_lease, secret_available
from .gate import (
    PolicyDenied,
    authorize_execution,
    normalize_trust_kernel_mode,
    require_execution_gate,
    require_work_item_gate,
    trust_kernel_mode,
)

__all__ = [
    "CONTRACT_SCHEMA",
    "CapabilityDenied",
    "CapabilityToken",
    "PolicyDenied",
    "authorize_execution",
    "capability_context",
    "enforce_active_capability",
    "get_current_capability_token",
    "get_secret",
    "compile_proposal_contract",
    "compile_trust_contract",
    "compile_turn_contract",
    "compile_workflow_contract",
    "issue_capability_token",
    "normalize_path",
    "normalize_trust_kernel_mode",
    "path_allowed",
    "require_active_capability",
    "require_capability",
    "SecretLease",
    "issue_secret_lease",
    "secret_available",
    "require_execution_gate",
    "require_work_item_gate",
    "tool_capability_error",
    "trust_kernel_mode",
    "validate_trust_contract",
]

from .policy_engine import (
    PolicyIntegrityError,
    authorize_tool_action,
    evaluate as evaluate_tool_policy,
    load_engine as load_policy_engine,
    require_tool_action,
    verify_integrity as verify_policy_integrity,
)
from .propose_confirm import (
    ChangeItem,
    ProposeConfirmError,
    confirm as confirm_change,
    propose as propose_change,
)
from .mutations import (
    execute_board_cancel,
    execute_email_send,
    guard_deploy_commit,
    guard_email_send,
    legacy_approval_enabled,
    propose_board_cancel,
    propose_deploy_commit,
    propose_email_send,
)

from .gate import enforce_design_gate
