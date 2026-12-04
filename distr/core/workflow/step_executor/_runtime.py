"""Runtime facade lookup so tests patching distr.core.workflow.step_executor work cleanly."""
import sys

PACKAGE_NAME = "distr.core.workflow.step_executor"


def se():
    return sys.modules[PACKAGE_NAME]
