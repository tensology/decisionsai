"""Shared runtime lookup so submodules honor monkeypatches on distr.core.workflow.dispatcher."""
from __future__ import annotations

import sys


def disp_mod():
    return sys.modules["distr.core.workflow.dispatcher"]
