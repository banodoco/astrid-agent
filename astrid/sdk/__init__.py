"""Lazy public SDK facade.

Importing ``astrid.sdk`` is intentionally transport-only. Product clients
must not pull local repositories, SQLite, CAS, or the retired thread store
into the normal import graph. Capability APIs and the protocol-only rendering
entrypoint remain available through lazy attribute resolution.
"""

from __future__ import annotations

import importlib

_EXPORTS = {
    "resolve_media_handle": ("media_handles", "resolve_media_handle"),
    "save_media": ("media_handles", "save_media"),
    "Checkout": ("timeline", "Checkout"),
    "MEDIA_TRANSCRIPT_SCHEMA": ("media_transcript", "SCHEMA"),
    "WHISPER_SOURCE": ("media_transcript", "WHISPER_SOURCE"),
    "write_transcript": ("media_transcript", "write_transcript"),
    "timeline_intent_words": ("timeline_intent", "words"),
    "select_capability_row": ("capability_selection", "select_capability_row"),
    "child_bridge_is_live": ("_child_bridge", "child_bridge_is_live"),
    "inherited_child_bridge": ("_child_bridge", "inherited_child_bridge"),
    "validate_child_policy": ("_child_bridge", "validate_child_policy"),
    "AstridClient": ("client", "AstridClient"),
    "AliasRecord": ("dto", "AliasRecord"),
    "Capability": ("dto", "Capability"),
    "CapabilityHandle": ("dto", "CapabilityHandle"),
    "CapabilityType": ("dto", "CapabilityType"),
    "DiscoveryResult": ("dto", "DiscoveryResult"),
    "EventStreamRecord": ("dto", "EventStreamRecord"),
    "ExecError": ("dto", "ExecError"),
    "InvocationResult": ("dto", "InvocationResult"),
    "MaterializedChildOutput": ("dto", "MaterializedChildOutput"),
    "Output": ("dto", "Output"),
    "Port": ("dto", "Port"),
    "Provenance": ("dto", "Provenance"),
    "SafetyDeclaration": ("dto", "SafetyDeclaration"),
    "AstridSDKError": ("exceptions", "AstridSDKError"),
    "CapabilityAmbiguousError": ("exceptions", "CapabilityAmbiguousError"),
    "CapabilityEventLogError": ("exceptions", "CapabilityEventLogError"),
    "CapabilityInvocationError": ("exceptions", "CapabilityInvocationError"),
    "CapabilityLeaseError": ("exceptions", "CapabilityLeaseError"),
    "CapabilityMissingInputError": ("exceptions", "CapabilityMissingInputError"),
    "CapabilityNotFoundError": ("exceptions", "CapabilityNotFoundError"),
    "CapabilityPreconditionError": ("exceptions", "CapabilityPreconditionError"),
    "CapabilityRuntimeError": ("exceptions", "CapabilityRuntimeError"),
    "CapabilityValidationError": ("exceptions", "CapabilityValidationError"),
    "UnsupportedCapabilityError": ("exceptions", "UnsupportedCapabilityError"),
    "RenderContext": ("rendering", "RenderContext"),
    "renderer_main": ("rendering", "renderer_main"),
    "resolve_runtime_data_root": ("storage_root", "resolve_runtime_data_root"),
    "support": ("rendering", "support"),
    "open_render": ("project_render", "open_render"),
    "TimelineEditError": ("timeline_editing", "TimelineEditError"),
    "clone_candidate": ("timeline_editing", "clone_candidate"),
    "add_track": ("timeline_editing", "add_track"),
    "add_shot": ("timeline_editing", "add_shot"),
    "place_media": ("timeline_editing", "place_media"),
    "replace_media": ("timeline_editing", "replace_media"),
    "duplicate": ("timeline_editing", "duplicate"),
    "remove": ("timeline_editing", "remove"),
    "move": ("timeline_editing", "move"),
    "frame_time": ("timeline.units", "frame_time"),
    "source_to_timeline_time": ("timeline.units", "source_to_timeline_time"),
    "timeline_to_source_time": ("timeline.units", "timeline_to_source_time"),
    "quantize_time": ("timeline.units", "quantize_time"),
    "quantize_interval": ("timeline.units", "quantize_interval"),
    "sequence": ("timeline_editing", "sequence"),
    "align": ("timeline_editing", "align"),
    "grid": ("timeline.units", "grid"),
    "fit_duration": ("timeline_editing", "fit_duration"),
    "reorder_layers": ("timeline_editing", "reorder_layers"),
    "add_authoring_shot": ("timeline_editing", "add_authoring_shot"),
    "duplicate_authoring_shot": ("timeline_editing", "duplicate_authoring_shot"),
    "remove_authoring_shot": ("timeline_editing", "remove_authoring_shot"),
    "move_occurrence_group": ("timeline_editing", "move_occurrence_group"),
    "open_authoring_bundle": ("authoring_bundle", "open_authoring_bundle"),
    "compile_authoring_candidate": ("authoring_bundle", "compile_authoring_candidate"),
    "validate_authoring_candidate": ("authoring_bundle", "validate_authoring_candidate"),
    "diff_authoring_candidate": ("authoring_bundle", "diff_authoring_candidate"),
    "format_authoring_inspection": ("authoring_bundle", "format_authoring_inspection"),
    "inspect_authoring_candidate": ("authoring_bundle", "inspect_authoring_candidate"),
    "preview_authoring_candidate": ("authoring_bundle", "preview_authoring_candidate"),
    "render_authoring_candidate_preview": ("authoring_bundle", "render_authoring_candidate_preview"),
    "authoring_media_inventory": ("authoring_bundle", "authoring_media_inventory"),
    "publish_authoring_candidate": ("authoring_bundle", "publish_authoring_candidate"),
    "approve_authoring_candidate": ("authoring_bundle", "approve_authoring_candidate"),
    "GenerationFacade": ("generation", "GenerationFacade"),
    "generate": ("generation", "generate"),
    "discover": ("invocation", "discover"),
    "get_capability": ("invocation", "get_capability"),
    "invoke": ("invocation", "invoke"),
    "invoke_result": ("invocation", "invoke_result"),
    "observe_task_invocation": ("invocation", "observe_task_invocation"),
    "ExecutionLifecycle": ("execution_request", "ExecutionLifecycle"),
    "ExecutionLimits": ("execution_request", "ExecutionLimits"),
    "ExecutionChecks": ("execution_request", "ExecutionChecks"),
    "ExecutionInput": ("execution_request", "ExecutionInput"),
    "ExecutionIntent": ("execution_request", "ExecutionIntent"),
    "ExecutionRetryPolicy": ("execution_request", "ExecutionRetryPolicy"),
    "ExecutionRequest": ("execution_request", "ExecutionRequest"),
    "ExecutionRequestError": ("execution_request", "ExecutionRequestError"),
    "ExecutionTarget": ("execution_request", "ExecutionTarget"),
    "ExecutionWorkflow": ("execution_request", "ExecutionWorkflow"),
    "TARGETED_EXECUTION_BINDING_CAPABILITY": ("execution_request", "TARGETED_EXECUTION_BINDING_CAPABILITY"),
    "execution_request_input_manifest": ("execution_request", "execution_request_input_manifest"),
    "merge_execution_input_manifest": ("execution_request", "merge_execution_input_manifest"),
    "normalize_execution_request": ("execution_request", "normalize_execution_request"),
    "reject_caller_execution_binding": ("execution_request", "reject_caller_execution_binding"),
    "require_targeted_execution_binding_support": ("execution_request", "require_targeted_execution_binding_support"),
}

# Submodules exported as modules rather than as one attribute of themselves.
# ``signals`` is the Plan 149 authoring surface: a pack writes
# ``from astrid.sdk import signals`` and receives the module itself.
_MODULE_EXPORTS = frozenset({"signals"})

_PRIVATE_EXPORTS = {
    "_apply_pack_permission_ids": ("discovery", "_apply_pack_permission_ids"),
    "_build_discovery_metadata": ("discovery", "_build_discovery_metadata"),
    "_capability_from_element": ("discovery", "_capability_from_element"),
    "_capability_from_executor": ("discovery", "_capability_from_executor"),
    "_capability_from_orchestrator": ("discovery", "_capability_from_orchestrator"),
    "_discover_pack_inventory": ("discovery", "_discover_pack_inventory"),
    "_element_kind_record": ("discovery", "_element_kind_record"),
    "_format_candidates": ("discovery", "_format_candidates"),
    "_generation_backend_record": ("discovery", "_generation_backend_record"),
    "_generation_feature_record": ("discovery", "_generation_feature_record"),
    "_generation_mode_record": ("discovery", "_generation_mode_record"),
    "_load_element_registry": ("discovery", "_load_element_registry"),
    "_load_executor_registry": ("discovery", "_load_executor_registry"),
    "_load_orchestrator_registry": ("discovery", "_load_orchestrator_registry"),
    "_load_registries": ("discovery", "_load_registries"),
    "_pack_permission_ids_by_pack_id": ("discovery", "_pack_permission_ids_by_pack_id"),
    "_pack_record": ("discovery", "_pack_record"),
    "_resolve_capability": ("discovery", "_resolve_capability"),
    "_resolve_capability_kindless": ("discovery", "_resolve_capability_kindless"),
    "_resolve_element_capability": ("discovery", "_resolve_element_capability"),
    "_resolve_executor_capability": ("discovery", "_resolve_executor_capability"),
    "_resolve_orchestrator_capability": ("discovery", "_resolve_orchestrator_capability"),
    "_split_canonical_element_id": ("discovery", "_split_canonical_element_id"),
    "_discover_invocation_manifest_path": ("invocation", "_discover_invocation_manifest_path"),
    "_normalize_executor_result": ("invocation", "_normalize_executor_result"),
    "_normalize_orchestrator_result": ("invocation", "_normalize_orchestrator_result"),
    "_payload_manifest_path": ("invocation", "_payload_manifest_path"),
    "_EXPLICIT_ONLY_IMAGE_MODES": ("generation", "_EXPLICIT_ONLY_IMAGE_MODES"),
    "_infer_image_mode": ("generation", "_infer_image_mode"),
    "_infer_video_mode": ("generation", "_infer_video_mode"),
    "_load_model_registry": ("generation", "_load_model_registry"),
    "_registry_load_kwargs": ("discovery", "_registry_load_kwargs"),
    "_resolve_execution": ("generation", "_resolve_execution"),
    "_json_safe": ("dto", "_json_safe"),
    "_json_safe_mapping": ("dto", "_json_safe_mapping"),
    "_error_payload_from_internal_error": ("exceptions", "_error_payload_from_internal_error"),
    "_internal_error_from_result": ("exceptions", "_internal_error_from_result"),
    "_sdk_error_from_event_exception": ("exceptions", "_sdk_error_from_event_exception"),
    "_sdk_error_from_exception": ("exceptions", "_sdk_error_from_exception"),
}

__all__ = sorted(set(_EXPORTS) | _MODULE_EXPORTS)


def __getattr__(name: str):
    if name in _MODULE_EXPORTS:
        return importlib.import_module(f".{name}", __name__)
    target = _EXPORTS.get(name) or _PRIVATE_EXPORTS.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module_name, attribute = target
    return getattr(importlib.import_module(f".{module_name}", __name__), attribute)
