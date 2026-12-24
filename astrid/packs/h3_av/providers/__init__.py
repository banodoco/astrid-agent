"""Provider-neutral surface for the H3 audiovisual pack (Plan 149 MOD-5)."""

from .reference_contract import (
    COMPONENTS,
    HOST_OPERATIONS,
    LOWERING_PRESETS,
    PROJECTION_OUTPUTS,
    ReferenceContractError,
    admit_projection_binding,
    mismatched_projection_port,
    operation_index,
    require_static_target,
    resolve_operation,
    validate_occurrence_declaration,
    validate_provider_occurrences,
)

__all__ = [
    "COMPONENTS",
    "HOST_OPERATIONS",
    "LOWERING_PRESETS",
    "PROJECTION_OUTPUTS",
    "ReferenceContractError",
    "admit_projection_binding",
    "mismatched_projection_port",
    "operation_index",
    "require_static_target",
    "resolve_operation",
    "validate_occurrence_declaration",
    "validate_provider_occurrences",
]
