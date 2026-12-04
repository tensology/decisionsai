"""Shared runtime lookup so submodules honor monkeypatches on distr.core.incoming.proposals."""
from __future__ import annotations

import sys


def prop_mod():
    return sys.modules["distr.core.incoming.proposals"]
