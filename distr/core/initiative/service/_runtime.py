"""Runtime facade lookup so tests patching distr.core.initiative.service work cleanly."""
import sys

PACKAGE_NAME = "distr.core.initiative.service"


def svc():
    return sys.modules[PACKAGE_NAME]
