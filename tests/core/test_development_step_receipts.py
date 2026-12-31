"""Receipts must remain scoped to the run, including repeated attempts."""
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from distr.core.db import Base
from distr.core.db.workflow import AutoWorkflow, AutoWorkflowRun, AutoWorkflowStep, AutoWorkflowStepResult
from distr.core.workflow.development_harness.state import _workflow_step_receipts


def test_workflow_receipts_do_not_inherit_another_run_and_preserve_attempt_order():
    engine = create_engine('sqlite:///:memory:')
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        workflow = AutoWorkflow(name='Development')
        db.add(workflow)
        db.flush()
        step = AutoWorkflowStep(workflow_id=workflow.id, name='Verify', status='passed')
        run = AutoWorkflowRun(workflow_id=workflow.id, status='cancelled')
        other = AutoWorkflowRun(workflow_id=workflow.id, status='completed')
        db.add_all([step, run, other])
        db.flush()
        db.add_all([
            AutoWorkflowStepResult(step_id=step.id, run_id=run.id, status='failed', agent_response='Failed check'),
            AutoWorkflowStepResult(step_id=step.id, run_id=other.id, status='passed', agent_response='Other run'),
            AutoWorkflowStepResult(step_id=step.id, run_id=run.id, status='passed', agent_response='Rechecked'),
        ])
        db.flush()
        receipts = _workflow_step_receipts(db, run.id)
        assert [r['status'] for r in receipts] == ['failed', 'passed']
        assert [r['output'] for r in receipts] == ['Failed check', 'Rechecked']
        assert all(r['step_id'] == step.id for r in receipts)
        assert receipts[0]['id'] < receipts[1]['id']
        assert _workflow_step_receipts(db, 99999) == []
