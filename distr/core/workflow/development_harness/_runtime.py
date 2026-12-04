"""Runtime facade lookup so tests patching distr.core.workflow.development_harness work cleanly."""
import sys

PACKAGE_NAME = "distr.core.workflow.development_harness"


def dh():
    return sys.modules[PACKAGE_NAME]
