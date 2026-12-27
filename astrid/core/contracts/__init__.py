"""Shared Astrid schema contracts used across executors and orchestrators.

Every name this package re-exports is resolved lazily (PEP 562), so importing
``astrid.core.contracts`` itself pulls in no submodule: a documentation or
dispatch path that only needs one contract pays only for that one. In
particular the launcher and ``generate`` help paths must not load the
``schema``, ``artifact_types`` or ``identifiers`` stacks (Plan 54 ``SP-27c``).

Attribute access is cached in the module globals on first use, so a resolved
name never costs a second lookup. ``__all__`` is the public surface and is
unchanged from the eager version.
"""

from __future__ import annotations

import importlib

# name -> submodule that defines it. Submodule names map to themselves so
# ``astrid.core.contracts.schema`` keeps working as an attribute read.
_EXPORTS: dict[str, tuple[str, tuple[str, ...]]] = {
    "artifact_types": (
        "ARTIFACT_TYPE_REGISTRY",
        "ArtifactTypeDescriptor",
        "ArtifactTypeRegistry",
        "ArtifactTypeRegistryError",
    ),
    "errors": (
        "AstridError",
        "AstridErrorEnvelope",
        "build_state_snapshot",
        "coerce_astrid_error",
        "error_from_result",
        "normalize_valid_options",
        "render_astrid_error",
        "wrap_degraded_error",
    ),
    "identifiers": (
        "IdentifierValidationError",
        "generate_group_id",
        "generate_run_id",
        "is_ulid",
        "require_ulid",
        "validate_timeline_slug",
        "validate_timeline_ulid",
    ),
    "managed_generation_result": (
        "MANAGED_GENERATION_RESULT_KIND",
        "MANAGED_GENERATION_RESULT_SCHEMA_VERSION",
        "PHASE_NAMES",
        "PHASE_STATUSES",
        "ManagedGenerationOutput",
        "ManagedGenerationPhaseOutcome",
        "ManagedGenerationResult",
        "ManagedGenerationResultError",
        "read_managed_generation_result",
        "validate_managed_generation_result",
    ),
    "project_theme": (
        "validate_project_identifier",
        "validate_theme_identifier",
    ),
    "schema": (
        "CACHE_MODES",
        "ISOLATION_MODES",
        "OUTPUT_MODES",
        "PORT_REQUIRED_TYPES",
        "AliasRecord",
        "CachePolicy",
        "CapabilityHandle",
        "CommandSpec",
        "IsolationMetadata",
        "Output",
        "Port",
        "Provenance",
        "SafetyDeclaration",
    ),
    "scoped_config": (
        "SCOPE_REGISTRY",
        "ScopedConfig",
        "ScopeKey",
        "ScopeRegistry",
        "ScopeRequest",
    ),
    "writer": (
        "TransactionControlError",
        "WriterBusyError",
        "WriterError",
        "WriterShutdownError",
        "WriterSidecarError",
    ),
}

_NAME_TO_MODULE: dict[str, str] = {}
for _module, _names in _EXPORTS.items():
    _NAME_TO_MODULE[_module] = _module
    for _name in _names:
        _NAME_TO_MODULE[_name] = _module

__all__ = [
    "ARTIFACT_TYPE_REGISTRY",
    "ArtifactTypeDescriptor",
    "ArtifactTypeRegistry",
    "ArtifactTypeRegistryError",
    "CACHE_MODES",
    "ISOLATION_MODES",
    "OUTPUT_MODES",
    "PORT_REQUIRED_TYPES",
    "AstridError",
    "AstridErrorEnvelope",
    "AliasRecord",
    "build_state_snapshot",
    "CachePolicy",
    "CapabilityHandle",
    "CommandSpec",
    "coerce_astrid_error",
    "error_from_result",
    "IsolationMetadata",
    "normalize_valid_options",
    "Output",
    "Port",
    "Provenance",
    "render_astrid_error",
    "SCOPE_REGISTRY",
    "SafetyDeclaration",
    "ScopeKey",
    "ScopeRegistry",
    "ScopeRequest",
    "ScopedConfig",
    "IdentifierValidationError",
    "generate_group_id",
    "generate_run_id",
    "is_ulid",
    "require_ulid",
    "validate_project_identifier",
    "validate_theme_identifier",
    "validate_timeline_slug",
    "validate_timeline_ulid",
    "wrap_degraded_error",
    "TransactionControlError",
    "WriterBusyError",
    "WriterError",
    "WriterShutdownError",
    "WriterSidecarError",
    "MANAGED_GENERATION_RESULT_KIND",
    "MANAGED_GENERATION_RESULT_SCHEMA_VERSION",
    "PHASE_NAMES",
    "PHASE_STATUSES",
    "ManagedGenerationOutput",
    "ManagedGenerationPhaseOutcome",
    "ManagedGenerationResult",
    "ManagedGenerationResultError",
    "read_managed_generation_result",
    "validate_managed_generation_result",
]


def __getattr__(name: str):
    module = _NAME_TO_MODULE.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    imported = importlib.import_module(f".{module}", __name__)
    value = imported if name == module else getattr(imported, name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_NAME_TO_MODULE))
