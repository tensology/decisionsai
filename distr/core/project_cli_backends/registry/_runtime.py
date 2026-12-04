"""Runtime facade lookup so tests patching distr.core.project_cli_backends.registry work cleanly."""
import sys

PACKAGE_NAME = "distr.core.project_cli_backends.registry"


def reg():
    return sys.modules[PACKAGE_NAME]
