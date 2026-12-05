"""Database model for system-collected action receipts."""

from __future__ import annotations

from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String, Text

from . import Base
from .time import utc_now_naive


class ActionReceipt(Base):
    """System-verified proof of a state-changing action during a run or step."""

    __tablename__ = "receipts"

    id = Column(Integer, primary_key=True)
    run_id = Column(Integer, ForeignKey("auto_workflow_runs.id"), nullable=True, index=True)
    execution_session_id = Column(
        Integer, ForeignKey("project_execution_sessions.id"), nullable=True, index=True
    )
    step_id = Column(Integer, ForeignKey("auto_workflow_steps.id"), nullable=True, index=True)
    project_id = Column(Integer, nullable=True, index=True)
    ticket_id = Column(Integer, ForeignKey("kanban_tickets.id"), nullable=True, index=True)

    action = Column(String, nullable=False)  # commit | push | working_tree | delete | move | file_edit | message_sent | lookup
    target = Column(String, nullable=False, default="")
    status = Column(String, nullable=False, default="verified")  # verified | unverified | failed
    summary = Column(String, nullable=False, default="")
    proof_json = Column(Text, nullable=False, default="{}")
    ts = Column(DateTime, default=utc_now_naive, nullable=False)


Index("ix_receipts_run_step", ActionReceipt.run_id, ActionReceipt.step_id)
Index("ix_receipts_session_action", ActionReceipt.execution_session_id, ActionReceipt.action)
