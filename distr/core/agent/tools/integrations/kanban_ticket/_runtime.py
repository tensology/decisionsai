"""Runtime facade lookup so tests patching distr.core.agent.tools.integrations.kanban_ticket work cleanly."""
import sys

PACKAGE_NAME = "distr.core.agent.tools.integrations.kanban_ticket"


def kt():
    return sys.modules[PACKAGE_NAME]
