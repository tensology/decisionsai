"""Self-Improving Planning Engine package.

Exports the seven phased subsystems:
  Phase 1: dsl, store (Data model + Planning DSL + persistence)
  Phase 2: graph (Page Graph + altitude & drill-down)
  Phase 3: compiler, routing (Plan-to-ticket compiler + complexity routing)
  Phase 4: orchestrator (Swarm / Development thread wave orchestration)
  Phase 5: renderer (Visual fidelity HTML/CSS + OpenPencil scene compiler)
  Phase 6: reviewer (Opt-in cross-model review & steered correction loop)
  Phase 7: telemetry (Performance, cost controls, budget enforcement)
"""
from __future__ import annotations

from .dsl import (
    DEFAULT_STARTER_DSL,
    VALID_EDGE_KINDS,
    VALID_ELEMENT_KINDS,
    VALID_LAYOUTS,
    VALID_STATES,
    CapabilitySpec,
    DataModelSpec,
    DslParseError,
    EdgeSpec,
    ElementSpec,
    FlowSpec,
    IntegrationSpec,
    PageSpec,
    PlanSpec,
    PlanValidationError,
    SectionSpec,
    ValidationIssue,
    parse_dsl,
    serialize_dsl,
    validate_plan_spec,
)

__all__ = [
    "DEFAULT_STARTER_DSL",
    "VALID_EDGE_KINDS",
    "VALID_ELEMENT_KINDS",
    "VALID_LAYOUTS",
    "VALID_STATES",
    "CapabilitySpec",
    "DataModelSpec",
    "DslParseError",
    "EdgeSpec",
    "ElementSpec",
    "FlowSpec",
    "IntegrationSpec",
    "PageSpec",
    "PlanSpec",
    "PlanValidationError",
    "SectionSpec",
    "ValidationIssue",
    "parse_dsl",
    "serialize_dsl",
    "validate_plan_spec",
]
