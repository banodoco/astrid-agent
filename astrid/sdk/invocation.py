"""Public SDK discovery and invocation helpers.

This module keeps invocation orchestration behind the SDK package boundary.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import math
import os
import platform
import re
import shutil
import sys
import tempfile
import time
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from astrid.core.contracts.binding import (
    BindingError,
    _is_truthy_flag,
    assert_provided_inputs_bound,
    expand_command,
)

from ._module import _sdk_module
from .exceptions import (
    AstridSDKError,
    CapabilityInvocationError,
    CapabilityMissingInputError,
    CapabilityPreconditionError,
    CapabilityValidationError,
    UnsupportedCapabilityError,
    _redact_message,
    _sdk_error_from_exception,
)
from .execution_request import (
    ExecutionRequest,
    ExecutionRequestError,
    merge_execution_input_manifest,
    merge_execution_request_inputs,
    normalize_execution_request,
    reject_caller_execution_binding,
)
from .results import DiscoveryResult, InvocationResult, _json_safe, _json_safe_mapping
from .task_spec import task_executable_spec

_MAX_GENERATION_METADATA_BYTES = 16 * 1024
_MAX_GENERATION_METADATA_DEPTH = 8
_INTERNAL_DISPATCH_TOKEN = object()


def _validate_generation_metadata(value: Any) -> dict[str, Any]:
    """Copy extensible generation metadata, including the optional ``gen`` contract.

    ``gen`` carries kind, origin, generator, model, mode, backend, target,
    machine, workflow_digest, task_id, run_id, seed, cost_usd, duration_ms,
    and tags. Preserve caller metadata and imported provenance as supplied;
    unavailable facts need not be invented to publish an older record.
    """
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise CapabilityValidationError("generation_intent.metadata must be an object")

    def copy_json(item: Any, *, path: str, depth: int = 0) -> Any:
        if depth > _MAX_GENERATION_METADATA_DEPTH:
            raise CapabilityValidationError(
                f"{path} exceeds the maximum metadata nesting depth of "
                f"{_MAX_GENERATION_METADATA_DEPTH}"
            )
        if item is None or isinstance(item, (str, bool, int)):
            return item
        if isinstance(item, float):
            if not math.isfinite(item):
                raise CapabilityValidationError(f"{path} must contain only finite JSON values")
            return item
        if isinstance(item, Mapping):
            copied: dict[str, Any] = {}
            for key, nested in item.items():
                if not isinstance(key, str) or not key:
                    raise CapabilityValidationError(
                        f"{path} keys must be non-empty strings"
                    )
                copied[key] = copy_json(nested, path=f"{path}.{key}", depth=depth + 1)
            return copied
        if isinstance(item, list):
            return [
                copy_json(nested, path=f"{path}[{index}]", depth=depth + 1)
                for index, nested in enumerate(item)
            ]
        raise CapabilityValidationError(
            f"{path} must contain only JSON objects, arrays, strings, numbers, booleans, or null"
        )

    copied = copy_json(value, path="generation_intent.metadata")
    try:
        encoded = json.dumps(
            copied,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError, RecursionError) as exc:
        raise CapabilityValidationError(
            "generation_intent.metadata must be valid UTF-8 JSON"
        ) from exc
    if len(encoded) > _MAX_GENERATION_METADATA_BYTES:
        raise CapabilityValidationError(
            "generation_intent.metadata must be at most "
            f"{_MAX_GENERATION_METADATA_BYTES} bytes"
        )
    return copied


def _expanded_config_hash(config: Mapping[str, Any]) -> str:
    """Hash the exact in-memory expansion sent to the renderer."""
    payload = json.dumps(
        config, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def discover(
    *,
    project_root: str | Path | None = None,
    extra_pack_roots: tuple[str, ...] = (),
    banodoco_config: Any | None = None,
    active_theme: str | Path | None = None,
    include_missing_roots: bool = False,
    kind: str | None = None,
) -> DiscoveryResult:
    sdk_module = _sdk_module()
    discovered_packs = sdk_module._discover_pack_inventory(
        project_root=project_root,
        extra_pack_roots=extra_pack_roots,
    )
    pack_permission_ids_by_pack_id = sdk_module._pack_permission_ids_by_pack_id(discovered_packs)
    executor_registry, orchestrator_registry, element_registry = sdk_module._load_registries(
        project_root=project_root,
        extra_pack_roots=extra_pack_roots,
        banodoco_config=banodoco_config,
        include_missing_roots=include_missing_roots,
        include_elements=True,
    )
    if element_registry is None:
        raise CapabilityInvocationError("element registry was not loaded")
    (
        packs,
        generation_backends,
        element_kinds,
        generation_features,
        generation_modes,
    ) = sdk_module._build_discovery_metadata(
        discovered_packs,
        element_registry=element_registry,
    )

    if pack_permission_ids_by_pack_id:
        executors = tuple(
            sdk_module._capability_from_executor(
                definition,
                executor_registry,
                pack_permission_ids_by_pack_id=pack_permission_ids_by_pack_id,
            )
            for definition in executor_registry.list()
        )
        orchestrators = tuple(
            sdk_module._capability_from_orchestrator(
                definition,
                orchestrator_registry,
                pack_permission_ids_by_pack_id=pack_permission_ids_by_pack_id,
            )
            for definition in orchestrator_registry.list()
        )
        elements = tuple(
            sdk_module._capability_from_element(
                definition,
                pack_permission_ids_by_pack_id=pack_permission_ids_by_pack_id,
            )
            for definition in element_registry.list()
        )
    else:
        executors = tuple(
            sdk_module._capability_from_executor(definition, executor_registry)
            for definition in executor_registry.list()
        )
        orchestrators = tuple(
            sdk_module._capability_from_orchestrator(definition, orchestrator_registry)
            for definition in orchestrator_registry.list()
        )
        elements = tuple(
            sdk_module._capability_from_element(definition)
            for definition in element_registry.list()
        )
    if kind is not None and kind not in ("action", "executor", "orchestrator", "element"):
        raise CapabilityValidationError(
            f"discover(kind=...) must be one of 'action', 'executor', 'orchestrator', "
            f"'element' — got {kind!r}"
        )
    executors = executors if kind in (None, "action", "executor") else ()
    orchestrators = orchestrators if kind in (None, "action", "orchestrator") else ()
    elements = elements if kind in (None, "element") else ()
    return DiscoveryResult(
        actions=executors + orchestrators,
        executors=executors,
        orchestrators=orchestrators,
        elements=elements,
        capabilities=executors + orchestrators + elements,
        packs=packs,
        generation_backends=generation_backends,
        element_kinds=element_kinds,
        generation_features=generation_features,
        generation_modes=generation_modes,
    )


def get_capability(
    capability_id: str,
    *,
    kind: Any | None = None,
    element_kind: str | None = None,
    project_root: str | Path | None = None,
    extra_pack_roots: tuple[str, ...] = (),
    include_elements: bool = True,
    banodoco_config: Any | None = None,
    active_theme: str | Path | None = None,
    include_missing_roots: bool = False,
    _registries: tuple[Any, Any, Any | None] | None = None,
):
    sdk_module = _sdk_module()
    if _registries is None:
        from .command_timing import stage as timing_stage

        with timing_stage("capability registries"):
            executor_registry, orchestrator_registry, element_registry = sdk_module._load_registries(
                project_root=project_root,
                extra_pack_roots=extra_pack_roots,
                banodoco_config=banodoco_config,
                include_missing_roots=include_missing_roots,
                include_elements=include_elements or kind == "element" or kind is None,
            )
    else:
        executor_registry, orchestrator_registry, element_registry = _registries

    from .command_timing import stage as timing_stage

    with timing_stage("capability lookup"):
        resolved = sdk_module._resolve_capability(
            capability_id,
            kind=kind,
            element_kind=element_kind,
            executor_registry=executor_registry,
            orchestrator_registry=orchestrator_registry,
            element_registry=element_registry,
        )
    # Keep direct describes consistent with discover(): pack-level and
    # capability-specific safety permissions are part of the public handle,
    # not only of the full inventory DTO.
    discovered_packs = sdk_module._discover_pack_inventory(
        project_root=project_root,
        extra_pack_roots=extra_pack_roots,
    )
    return sdk_module._apply_pack_permission_ids(
        resolved,
        pack_permission_ids_by_pack_id=sdk_module._pack_permission_ids_by_pack_id(discovered_packs),
    )


def _normalize_executor_result(result: Any) -> dict[str, Any]:
    payload = {
        "executor_id": result.executor_id,
        "kind": result.kind,
        "command": result.command,
        "cwd": result.cwd,
        "env": result.env,
        "payload": result.payload,
        "returncode": result.returncode,
        "dry_run": result.dry_run,
        "skipped": result.skipped,
        "skipped_reason": result.skipped_reason,
        "missing_binaries": result.missing_binaries,
        "error": result.error,
        "ok": result.ok,
        "run_id": getattr(result, "run_id", None),
        "run_root": getattr(result, "run_root", None),
        "outputs": getattr(result, "outputs", {}),
        "executor_version": getattr(result, "executor_version", None),
    }
    return _json_safe_mapping(payload)


def _normalize_orchestrator_result(result: Any) -> dict[str, Any]:
    return _json_safe_mapping(result.to_dict())


def _validate_manifest_preview_inputs(
    capability: Any,
    *,
    inputs: Mapping[str, Any] | None,
    orchestrator_args: tuple[str, ...],
) -> dict[str, Any]:
    """Validate only manifest-owned inputs for a read-only invocation preview.

    Dry-run is deliberately a ledger/manifest operation.  It must not build a
    runner request (which imports project/run helpers), inspect an output tree,
    or resolve a local project.  Port requirements and declared orchestrator
    inputs are still checked here so callers retain the useful typed failures
    they receive from a live admission attempt.
    """

    values = dict(inputs or {})
    ports = tuple(getattr(capability, "inputs", ()) or ())
    # Defaults belong to the manifest ledger.  Include them in the effective
    # preview values without consulting runtime or project state.
    for port in ports:
        if port.name not in values and getattr(port, "default", None) is not None:
            values[port.name] = port.default
    from .actions import validate_action_inputs
    validate_action_inputs(capability, values)
    missing = [
        str(port.name)
        for port in ports
        if bool(getattr(port, "required", False))
        and getattr(port, "default", None) is None
        and values.get(port.name) in (None, "")
    ]
    if missing:
        raise CapabilityMissingInputError(
            f"{capability.capability_type} {capability.id!r} missing required input(s): "
            f"{', '.join(missing)}"
        )

    if capability.capability_type == "executor":
        metadata = capability.definition.get("metadata", {})
        choices = metadata.get("input_choices") if isinstance(metadata, Mapping) else None
        if isinstance(choices, Mapping):
            for input_name, raw_options in choices.items():
                if not isinstance(raw_options, (list, tuple)) or input_name not in values:
                    continue
                options = tuple(str(option) for option in raw_options)
                if str(values[input_name]) not in options:
                    rendered = ", ".join(options)
                    raise CapabilityValidationError(
                        f"invalid {input_name} {values[input_name]!r} for executor "
                        f"{capability.id!r}; valid options: {rendered}; recovery: retry with "
                        f"--{str(input_name).replace('_', '-')} <one of: {rendered}>"
                    )
        requirements = (
            metadata.get("input_requirements_by_choice")
            if isinstance(metadata, Mapping)
            else None
        )
        if isinstance(requirements, Mapping):
            for selector, choices_by_value in requirements.items():
                selected = values.get(str(selector))
                if selected is None or not isinstance(choices_by_value, Mapping):
                    continue
                required = choices_by_value.get(str(selected))
                if not isinstance(required, (list, tuple)):
                    continue
                missing_choice = [
                    str(name)
                    for name in required
                    if values.get(str(name)) in (None, "")
                ]
                if missing_choice:
                    raise CapabilityMissingInputError(
                        f"executor {capability.id!r} missing required input(s) for "
                        f"{selector}={selected!r}: {', '.join(missing_choice)}"
                    )
    else:
        declared = {str(port.name) for port in ports}
        unknown = sorted(set(values) - declared)
        if unknown:
            declared_hint = ", ".join(sorted(declared)) or "none"
            raise CapabilityValidationError(
                f"orchestrator {capability.id!r} does not declare SDK input(s): "
                f"{', '.join(unknown)}; declared inputs: {declared_hint}. recovery: pass the "
                "runtime flags through orchestrator_args=(\"--flag\", \"value\") and retry"
            )

    return _json_safe_mapping(values)


def _manifest_dry_run_result(
    capability: Any,
    *,
    inputs: Mapping[str, Any] | None,
    outputs: Mapping[str, Any] | None,
    brief: Path | str | None,
    python_exec: str | None,
    out: Path | str | None = None,
    orchestrator_args: tuple[str, ...] = (),
) -> tuple[dict[str, Any], bool]:
    """Build the stable no-side-effect preview envelope from a capability DTO."""

    validation_inputs = dict(inputs or {})
    if brief is not None:
        validation_inputs.setdefault("brief", brief)
    preview_inputs = _validate_manifest_preview_inputs(
        capability,
        inputs=validation_inputs,
        orchestrator_args=orchestrator_args,
    )
    if brief is not None:
        preview_inputs.setdefault("brief", _json_safe(brief))
    if python_exec is not None:
        preview_inputs.setdefault("python_exec", python_exec)
    preview = {
        "kind": "manifest-ledger",
        "capability_id": str(capability.id),
        "inputs": preview_inputs,
        "outputs": _json_safe_mapping(dict(outputs or {})),
    }
    command = _manifest_preview_command(
        capability,
        inputs=preview_inputs,
        outputs=outputs,
        brief=brief,
        python_exec=python_exec,
        out=out,
        orchestrator_args=orchestrator_args,
    )
    if capability.capability_type == "executor":
        return {
            "executor_id": capability.id,
            "kind": capability.native_kind,
            "command": command,
            "cwd": None,
            "env": {},
            "payload": {"preview": preview},
            "returncode": None,
            "dry_run": True,
            "skipped": False,
            "skipped_reason": "",
            "missing_binaries": [],
            "error": None,
            "ok": True,
            "run_id": None,
            "run_root": None,
            "outputs": {},
            "executor_version": None,
        }, True

    runtime = capability.definition.get("runtime", {})
    runtime_kind = runtime.get("kind") if isinstance(runtime, Mapping) else None
    return {
        "orchestrator_id": capability.id,
        "kind": capability.native_kind,
        "runtime_kind": runtime_kind or "unknown",
        "command": command,
        "planned_commands": [command] if command else [],
        "cwd": None,
        "env": {},
        "returncode": None,
        "dry_run": True,
        "outputs": {},
        "errors": [],
        "plan": {
            "steps": [],
            "summary": "manifest-ledger preview; execution deferred to the runtime",
        },
        "preview": preview,
        "ok": True,
    }, True


def _invoke_local_orchestrator(
    capability: Any,
    *,
    project: str | None,
    inputs: Mapping[str, Any],
    outputs: Mapping[str, Any] | None,
    out: Path | str | None,
    brief: Path | str | None,
    python_exec: str | None,
    verbose: bool,
    orchestrator_args: tuple[str, ...],
) -> InvocationResult:
    """Run a parent orchestrator through the public SDK boundary.

    Parent orchestrators are launchers, not Runtime executor registrations.
    Their child executor calls still use the connected Runtime client from
    the orchestrator process.  Sending the parent itself to Runtime task
    admission would require the GenericPackHost to claim a second capability
    class and would lose the caller's local output root.
    """
    from astrid.core.execution.orchestrator.runner import (
        OrchestratorRunRequest,
        run_orchestrator,
    )

    request = OrchestratorRunRequest(
        orchestrator_id=str(capability.id),
        out=out,
        project=project,
        inputs=dict(inputs),
        outputs=dict(outputs or {}),
        brief=brief,
        python_exec=python_exec,
        verbose=verbose,
        # The public SDK has already resolved an explicit project and an
        # output root.  Mark it as resolved so the runner can retain the
        # caller-owned output directory while the child receives the project
        # identity through its normal environment/arguments.
        project_was_auto_resolved=True,
        invocation="sdk",
        run_root=out,
        orchestrator_args=tuple(orchestrator_args),
    )
    result = run_orchestrator(request)
    raw_result = _normalize_orchestrator_result(result)
    raw_result["dispatch"] = "public_sdk_local_orchestrator"
    raw_result["kernel_run_id"] = None
    raw_result["kernel_task_id"] = None
    raw_result["kernel_attempt_id"] = None
    error = None
    if not result.ok:
        errors = raw_result.get("errors")
        message = (
            str(errors[0].get("message"))
            if isinstance(errors, list) and errors and isinstance(errors[0], Mapping)
            else f"orchestrator {capability.id!r} failed"
        )
        error = {
            "code": "orchestrator_runtime",
            "message": message,
            "sdk_error": "OrchestratorRunnerError",
            "sdk_category": "runtime",
        }
    return InvocationResult(
        capability_id=capability.id,
        capability_type=capability.capability_type,
        native_kind=capability.native_kind,
        ok=bool(result.ok),
        error=error,
        manifest_path=None,
        raw_result=raw_result,
        run_id=None,
        run_root=str(Path(out).expanduser().resolve()) if out not in (None, "") else None,
        outputs=_json_safe_mapping(dict(result.outputs or {})),
        executor_version=None,
        kernel_run_id=None,
        kernel_task_id=None,
        kernel_attempt_id=None,
    )


def _manifest_preview_command(
    capability: Any,
    *,
    inputs: Mapping[str, Any],
    outputs: Mapping[str, Any] | None,
    brief: Path | str | None,
    python_exec: str | None,
    out: Path | str | None = None,
    orchestrator_args: tuple[str, ...] = (),
) -> list[str]:
    """Expand a manifest command through the same lossless contract as execution."""

    definition = capability.definition
    ports = tuple(getattr(capability, "inputs", ()) or ())
    values: dict[str, Any] = {str(key): value for key, value in inputs.items()}
    for port in ports:
        if port.name not in values and getattr(port, "default", None) is not None:
            values[port.name] = port.default
    values.setdefault("brief", brief)
    values.setdefault("python_exec", python_exec or "python")
    values.setdefault("verbose", "false")
    if out not in (None, ""):
        values["out"] = out
    elif isinstance(outputs, Mapping) and "out" in outputs:
        values["out"] = outputs.get("out")
    else:
        # The runtime supplies each attempt's private staging directory; a
        # preview has none yet, so it shows where that value goes.
        values["out"] = "<runtime staging dir>"

    metadata = definition.get("metadata", {})
    append_pipeline_out = False
    if capability.capability_type == "executor":
        raw_command = definition.get("command")
        if not isinstance(raw_command, Mapping):
            module = metadata.get("runtime_module") if isinstance(metadata, Mapping) else None
            if not isinstance(module, str) or not module:
                return []
            argv: list[str] = ["{python_exec}", "-m", module]
            append_pipeline_out = out not in (None, "")
            raw_command = {"argv": argv}
    else:
        runtime = definition.get("runtime")
        raw_command = runtime.get("command") if isinstance(runtime, Mapping) else None
    if not isinstance(raw_command, Mapping):
        return []
    raw_argv = raw_command.get("argv")
    if not isinstance(raw_argv, (list, tuple)):
        return []
    brief_placeholders = ("{brief_out}", "{brief_copy}", "{brief_slug}")
    if values.get("brief") not in (None, "") and any(
        isinstance(part, str) and any(token in part for token in brief_placeholders)
        for part in raw_argv
    ):
        # Match the canonical executor builder's reserved brief values without
        # creating its output directory or running the executor.
        from astrid.core.execution.executor.runner import _default_brief_slug

        brief_path = Path(str(values["brief"])).expanduser().resolve()
        output_path = Path(str(values["out"]))
        if str(values["out"]) != "<runtime staging dir>":
            output_path = output_path.expanduser().resolve()
        brief_slug = str(values.get("brief_slug") or _default_brief_slug(brief_path, output_path))
        brief_out = output_path / "briefs" / brief_slug
        values.setdefault("brief_slug", brief_slug)
        values.setdefault("brief_out", str(brief_out))
        values.setdefault("brief_copy", str(brief_out / "brief.txt"))
    if "{orchestrator_args}" in raw_argv:
        flattened: list[Any] = []
        for part in raw_argv:
            if part == "{orchestrator_args}":
                flattened.extend(str(value) for value in orchestrator_args)
            else:
                flattened.append(part)
        raw_command = {**raw_command, "argv": flattened}
    try:
        result = expand_command(raw_command, ports, values, metadata)
        assert_provided_inputs_bound(result, ports, values, metadata)
    except BindingError as exc:
        if str(exc).startswith("missing mapped input"):
            raise CapabilityMissingInputError(
                f"capability {capability.id!r}: {exc}"
            ) from exc
        raise CapabilityValidationError(f"capability {capability.id!r}: {exc}") from exc
    command = list(result.argv)
    if append_pipeline_out:
        command.extend(("--out", str(values["out"])))
    return command


def _repeatable_string_input_names(capability: Any) -> frozenset[str]:
    """Return command-mapped string ports that explicitly accept repeats.

    This is intentionally narrower than the generic command binder's list
    handling: the public child boundary only admits repeated JSON strings when
    the admitted action declares that exact repeatable string mapping.
    """
    definition = getattr(capability, "definition", {})
    command = definition.get("command") if isinstance(definition, Mapping) else None
    if not isinstance(command, Mapping):
        return frozenset()
    input_args = command.get("input_args")
    if not isinstance(input_args, (list, tuple)):
        return frozenset()
    ports = {
        str(port.name): port
        for port in (getattr(capability, "inputs", ()) or ())
        if getattr(port, "name", None)
    }
    return frozenset(
        str(mapping["input"])
        for mapping in input_args
        if isinstance(mapping, Mapping)
        and type(mapping.get("input")) is str
        and mapping.get("repeatable") is True
        and mapping["input"] in ports
        and str(getattr(ports[mapping["input"]], "type", "")).lower() == "string"
    )


def _validate_timeline_visualize_inputs(
    inputs: Mapping[str, Any] | None,
    *,
    project: str | None,
    project_root: str | Path | None = None,
    out: str | Path | None = None,
    _client: Any | None = None,
) -> dict[str, Any]:
    """Validate visualization's selector/ownership contract before admission.

    This is intentionally read-only.  Timeline visualization's runner repeats
    the checks as defense-in-depth, but a public SDK call must reject a
    foreign, missing, or malformed timeline before kernel admission.
    """

    values = dict(inputs or {})
    if "revision_diff" in values:
        raise CapabilityValidationError("revision_diff is host-owned and cannot be supplied")
    if values.get("view") == "diff":
        if out not in (None, "") or not isinstance(project, str) or not project.strip():
            raise CapabilityValidationError("revision diff requires an explicit project and managed output")
        if (values.get("mode") == "inputs" or values.get("rendered_video") is not None
                or any(name in values for name in ("timeline_source", "filmstrip_authority", "transcript_file", "transcript.json"))):
            raise CapabilityValidationError("revision diff cannot substitute input-only or caller-rendered authority")
        compiled = _prepare_timeline_revision_diff(
            project=project, timeline_ref=values.get("timeline_slug") or values.get("timeline_ref"),
            before_revision_id=values.get("before_revision_id"), after_revision_id=values.get("after_revision_id"),
            _client=_client)
        return {"mode": "revision_diff", "revision_diff": compiled}
    raw_formats = values.get("formats")
    if raw_formats is not None:
        if isinstance(raw_formats, str):
            raw_formats = [raw_formats]
        if not isinstance(raw_formats, (list, tuple, set)):
            raise CapabilityValidationError(
                "rendering.timeline_visualize formats must be a list of png or md"
            )
        formats = {
            part.strip().lower()
            for token in raw_formats
            for part in str(token).split(",")
            if part.strip()
        }
        if not formats:
            raise CapabilityValidationError(
                "rendering.timeline_visualize formats must contain png or md"
            )
        allowed = {"png", "md"}
        invalid = sorted(formats - allowed)
        if invalid:
            raise CapabilityValidationError(
                f"invalid visualization format(s): {', '.join(invalid)}; "
                "choose png or md; the legacy SVG/all formats were removed"
            )
    if out not in (None, ""):
        raise CapabilityValidationError(
            "--out is not supported for project timeline visualization; "
            "omit it and use the returned durable manifest_path"
        )
    # Timeline files are authoring/migration inputs only.  A live product
    # invocation must address a runtime-owned timeline by its stable ref.
    if "timeline_source" in values:
        raise CapabilityValidationError(
            "timeline_source is not a supported product input; use timeline_slug "
            "or the runtime-selected default"
        )
    if "filmstrip_authority" in values:
        raise CapabilityValidationError("filmstrip_authority is host-owned and cannot be supplied")
    if "transcript_file" in values or "transcript.json" in values:
        raise CapabilityValidationError(
            "transcript input is host-owned; config.app.transcript supplies the CAS object"
        )
    from astrid.packs.rendering.actions.timeline_visualize.inspection_contract import (
        inspection_options,
    )
    try:
        inspection_options(values)
    except ValueError as exc:
        raise CapabilityValidationError(str(exc)) from exc
    view = values.get("view") or "contact"
    if view not in {"contact", "motion"}:
        raise CapabilityValidationError("view must be contact or motion")
    removed = [
        name for name in ("all", "from_view", "focus", "refresh_root", "layout", "filmstrip", "scope")
        if values.get(name) not in (None, "", False, [])
    ]
    if removed:
        flags = ", ".join(f"{name.replace('_', '-')}" for name in removed)
        raise CapabilityValidationError(
            f"legacy structural visualization options were removed ({flags}); "
            "use the filmstrip's --range/--at/--shot/--clip/--asset controls"
        )
    if not isinstance(project, str) or not project.strip():
        raise CapabilityValidationError("filmstrip review requires project=<slug>")
    if values.get("project_slug") not in (None, "", project):
        raise CapabilityValidationError("project_slug does not match project")
    from astrid.packs.rendering.actions.timeline_visualize.filmstrip_options import (
        filmstrip_options,
    )

    from .timeline_filmstrip import prepare_filmstrip
    try:
        filmstrip_options(values)
    except ValueError as exc:
        raise CapabilityValidationError(str(exc)) from exc
    context = prepare_filmstrip(values, project=project, client=_client)
    if values.get("mode") == "scene_only":
        context = {**context, "mode": "scene_only"}
    if any(values.get(name) not in (None, "") for name in ("frame", "at", "range")):
        snapshot = (
            context.get("capture_snapshot") if values.get("composed_capture") else None
        ) or context.get("filmstrip_snapshot") or context.get("input_snapshot")
        if (isinstance(snapshot, Mapping)
                and (snapshot.get("metadata") or {}).get("timeline_range") is not None):
            from astrid.packs.rendering.actions.timeline_visualize.render_clock import RenderClock

            options = filmstrip_options(values)
            clock = RenderClock(snapshot)
            try:
                if options.get("frame") is not None:
                    clock.validate_frame(options["frame"])
                if options.get("at") is not None:
                    clock.validate_timestamp(options["at"])
                if options.get("range") is not None:
                    clock.validate_range(*options["range"])
            except (TypeError, ValueError, ZeroDivisionError) as exc:
                raise CapabilityValidationError(str(exc)) from exc
    from copy import deepcopy
    # These snapshots are host-prepared immutable closures. Carry resource
    # identity in derived metadata; never rewrite their authored config.
    for key in ("capture_snapshot", "input_snapshot", "filmstrip_snapshot"):
        snapshot = context.get(key)
        if isinstance(snapshot, Mapping):
            snapshot = deepcopy(dict(snapshot))
            config = snapshot.get("config", snapshot)
            binding = _admitted_timeline_element_resources(config)
            snapshot.setdefault("metadata", {})["element_resources"] = binding
            snapshot["metadata"]["element_resource_binding_hash"] = _expanded_config_hash(binding)
            context[key] = snapshot
    return context


def _payload_manifest_path(raw_result: Mapping[str, Any]) -> str | None:
    payload = raw_result.get("payload")
    if not isinstance(payload, Mapping):
        return None
    for key in ("manifest_path", "manifest"):
        value = payload.get(key)
        if not isinstance(value, str):
            continue
        path = Path(value).expanduser().resolve()
        if path.name == "manifest.json":
            return str(path)
    return None


_RENDER_PROFILE_REQUIRED_FIELDS = (
    "width",
    "height",
    "fps_rational",
    "time_base",
    "container",
    "video_codec",
    "video_profile",
    "video_level",
    "pixel_format",
    "duration_tolerance",
)
_RENDER_PROFILE_AUDIO_FIELDS = (
    "audio_codec",
    "audio_sample_rate",
    "audio_channel_layout",
)
_RENDER_PROFILE_ALLOWED_FIELDS = frozenset(
    (*_RENDER_PROFILE_REQUIRED_FIELDS, *_RENDER_PROFILE_AUDIO_FIELDS)
)
_RENDER_PROFILE_EXAMPLE = {
    "width": 1920,
    "height": 1080,
    "fps_rational": [30, 1],
    "time_base": [1, 90000],
    "container": "mp4",
    "video_codec": "h264",
    "video_profile": None,
    "video_level": None,
    "pixel_format": "yuv420p",
    "audio_codec": "aac",
    "audio_sample_rate": 48000,
    "audio_channel_layout": "stereo",
    "duration_tolerance": 1,
}


def _render_profile_guidance() -> str:
    example = json.dumps(_RENDER_PROFILE_EXAMPLE, separators=(",", ":"))
    return (
        "--profile uses the flat RenderProfile v1 object (no video/audio nesting); "
        "audio_codec, audio_sample_rate, and audio_channel_layout must be supplied "
        "together or all omitted. Explicit profiles must match the authoritative "
        "theme canvas; set theme_overrides.visual.canvas for a different size. "
        f"Complete Remotion MP4 example: {example}"
    )


def _validate_explicit_render_profile(profile: Any) -> None:
    """Validate the frozen flat profile contract before kernel admission."""

    if profile is None:
        return
    if not isinstance(profile, Mapping):
        raise CapabilityValidationError(
            f"invalid render profile: expected a JSON object. {_render_profile_guidance()}"
        )
    missing = [field for field in _RENDER_PROFILE_REQUIRED_FIELDS if field not in profile]
    unknown = sorted(str(field) for field in profile if field not in _RENDER_PROFILE_ALLOWED_FIELDS)
    key_issues: list[str] = []
    if missing:
        key_issues.append("missing required field(s): " + ", ".join(missing))
    if unknown:
        key_issues.append("unknown field(s): " + ", ".join(unknown))
    if key_issues:
        raise CapabilityValidationError(
            "invalid render profile: " + "; ".join(key_issues) + ". " + _render_profile_guidance()
        )
    from astrid.core.rendering.contracts import RenderProfile

    try:
        RenderProfile.from_dict(profile)
    except (TypeError, ValueError) as exc:
        raise CapabilityValidationError(
            f"invalid render profile: {exc}. {_render_profile_guidance()}"
        ) from exc


def _audio_only_bounce(values: dict[str, Any]) -> str | None:
    """Resolve an audio-only bounce in place and name its container; ``None`` for a picture render.

    ``audio_only`` asks for the mix alone, and so does an explicit profile naming
    a lossless audio container. A bounce is always ``rendering.ffmpeg``'s (it
    launches no Remotion or Chromium), so a request naming another renderer is
    refused rather than re-routed, and an unnamed output becomes
    ``hype.<container>``.
    """

    from astrid.core.rendering.contracts import AUDIO_ONLY_CODECS, FFMPEG_RENDERER_ID
    from astrid.core.rendering.profile import audio_only_container

    profile = values.get("profile")
    switch = values.get("audio_only")
    if (switch in (None, "") or not _is_truthy_flag(switch)) and not (
        isinstance(profile, Mapping)
        and profile.get("container") in AUDIO_ONLY_CODECS
    ):
        return None
    selector = values.get("selector")
    if selector not in (None, "", FFMPEG_RENDERER_ID):
        raise CapabilityValidationError(
            "audio_only bounces the mix with rendering.ffmpeg and launches no "
            "Remotion or Chromium; omit the selector or select rendering.ffmpeg"
        )
    values["selector"] = FFMPEG_RENDERER_ID
    try:
        container = audio_only_container(profile, str(values.get("output_name") or ""))
    except ValueError as exc:
        raise CapabilityValidationError(str(exc)) from exc
    if values.get("output_name") in (None, ""):
        values["output_name"] = f"hype.{container}"
    return container


def _validate_managed_profile_theme_compatibility(
    profile: Mapping[str, Any] | None,
    *,
    timeline: Mapping[str, Any],
    registry: Mapping[str, Any],
    timeline_slug: str,
) -> None:
    """Reject canvas/fps profiles that cannot match the canonical theme.

    This is intentionally managed-ref-only. Explicit file-mode callers retain
    the renderer's historical support-selection semantics.
    """

    if profile is None:
        return
    from astrid.core.rendering.profile import resolve_render_profile

    try:
        authoritative = resolve_render_profile(
            timeline,
            registry,
            audio_ownership="rendered",
        )
    except (TypeError, ValueError, OSError, FileNotFoundError) as exc:
        raise CapabilityValidationError(
            f"cannot resolve authored timeline canvas for canonical timeline "
            f"{timeline_slug!r}: {exc}. Fix the timeline theme and retry"
        ) from exc

    mismatches: list[str] = []
    for field, expected in (
        ("width", authoritative.width),
        ("height", authoritative.height),
        ("fps_rational", list(authoritative.fps_rational)),
    ):
        requested = profile.get(field)
        if requested != expected:
            mismatches.append(
                f"{field}={requested!r} (authored timeline canvas produces {expected!r})"
            )
    if mismatches:
        raise CapabilityValidationError(
            f"invalid render profile for canonical timeline {timeline_slug!r}: "
            + "; ".join(mismatches)
            + ". Explicit profiles must match the authored timeline canvas; "
            "use the default profile from timelines render --help or set "
            "theme_overrides.visual.canvas to the requested width, height, and fps, then retry"
        )


def _validate_managed_speech_inputs(values: Mapping[str, Any]) -> None:
    """Validate frozen speech metadata before managed-render admission.

    Speech annotations and their render occurrences are an immutable render
    input contract.  Keep the projector as the single semantic validator so
    filmstrip preparation and render admission cannot disagree about digest,
    timing, or occurrence shape.  This helper deliberately does not discover
    transcript files or infer missing occurrences.
    """

    fields = (
        "speech_annotations",
        "transcript_annotations",
        "speech_occurrences",
        "source_audio_digest",
        "transcript_digest",
        "annotation_digest",
        "correction_version",
        "timing_method",
        "speech_coverage",
    )
    if not any(key in values and values[key] is not None for key in fields):
        return
    annotations = values.get("speech_annotations", values.get("transcript_annotations"))
    occurrences = values.get("speech_occurrences")
    if annotations is not None and not isinstance(annotations, list):
        raise CapabilityValidationError("speech_annotations must be a list of objects")
    if occurrences is not None and not isinstance(occurrences, list):
        raise CapabilityValidationError("speech_occurrences must be a list of objects")
    from astrid.packs.rendering.actions.timeline_visualize.speech_projection import (
        SpeechProjectionError,
        project_speech_annotations,
    )

    try:
        project_speech_annotations(
            annotations or [],
            occurrences or [],
            source_audio_digest=values.get("source_audio_digest"),
            transcript_digest=values.get("transcript_digest"),
            annotation_digest=values.get("annotation_digest"),
            correction_version=values.get("correction_version", 0),
            timing_method=values.get("timing_method"),
            coverage=values.get("speech_coverage"),
        )
    except SpeechProjectionError as exc:
        raise CapabilityValidationError(f"invalid frozen speech metadata: {exc}") from exc


def _validate_render_input_mode(inputs: Mapping[str, Any]) -> bool:
    """Select file mode without resolving scope or granting file authority."""
    for name in ("timeline_authority", "timeline_snapshot"):
        if name in inputs:
            raise CapabilityValidationError(
                f"caller-supplied {name} is not accepted; canonical render authority is host-owned"
            )
    file_mode = inputs.get("timeline") not in (None, "")
    if file_mode:
        if inputs.get("timeline_ref") not in (None, ""):
            raise CapabilityValidationError(
                "timeline and timeline_ref are mutually exclusive; use timeline for explicit "
                "file mode or timeline_ref for canonical managed mode"
            )
        if "expected_version" in inputs:
            raise CapabilityValidationError("expected_version is only valid with timeline_ref")
    return file_mode


_GIB = 1024**3


def _admitted_timeline_element_resources(config: Mapping[str, Any], *, registry=None, packs=None) -> dict[str, Any]:
    """Project declaration-owned resources beside immutable authored clips.

    The same admitted registry that chooses the rendering element resolves
    identity. No directory scan or resource basename supplies an owner.
    """
    from copy import deepcopy

    from astrid.core.element.registry import load_default_registry
    from astrid.core.foundation.paths import REPO_ROOT
    from astrid.core.pack.discovery import discover_pack_metadata
    clips = [clip for clip in config.get("clips", []) if isinstance(clip, Mapping)]
    candidates = [clip for clip in clips if isinstance(clip.get("elementRef"), Mapping)
                  or clip.get("clipType") not in (None, "", "video", "audio", "image", "shot")]
    if not candidates:
        return {}
    registry = registry or load_default_registry()
    if packs is None:
        packs = [row.pack for row in discover_pack_metadata(project_root=Path(REPO_ROOT))]
    bound = {}
    from astrid.core.rendering.project_elements import selection_key, selections

    project_selections = {selection_key(row["reference"]) for row in selections(config)}
    for clip in candidates:
        ref = clip.get("elementRef")
        explicit = isinstance(ref, Mapping)
        ref = ref if explicit else {"kind": "effects", "id": clip.get("clipType")}
        if explicit and all(key in ref for key in ("packId", "kind", "id", "revision")) and selection_key(ref) in project_selections:
            # Project source is staged by the Remotion renderer. It does not
            # nominate checkout-local native motion modules for review tools.
            continue
        clip_id, element_id, kind = clip.get("id"), ref.get("id"), ref.get("kind")
        if not all(isinstance(value, str) and value for value in (clip_id, element_id, kind)):
            raise CapabilityValidationError("element resource binding requires exact clip/element/kind identities")
        try:
            element = registry.get(kind, element_id, pack_id=ref.get("packId"))
        except KeyError as exc:
            if not explicit:
                # Unregistered legacy clip types keep the existing truthful
                # mirror path; they cannot nominate a native motion module.
                continue
            raise CapabilityValidationError("element resource owner is not admitted") from exc
        pack_id = element.metadata.get("pack_id") or element.source.removeprefix("pack:")
        matching = [pack for pack in packs if pack.id == pack_id and
                    Path(element.root).resolve().is_relative_to(Path(pack.root).resolve())]
        if len(matching) != 1:
            raise CapabilityValidationError("element owner is absent or ambiguous in admitted declarations")
        pack = matching[0]
        declaration = pack.rendering.get(f"{element.kind}/{element.id}")
        if not isinstance(declaration, Mapping) or declaration.get("type") != "element":
            raise CapabilityValidationError("element has no exact V3 rendering declaration")
        root = Path(pack.root).resolve()
        def admitted_path(relative):
            relative = Path(relative)
            path = root / relative
            if (relative.is_absolute() or ".." in relative.parts or not path.is_file()
                    or any(part.is_symlink() for part in (path, *path.parents))
                    or not path.resolve().is_relative_to(root)):
                raise CapabilityValidationError("element resource is unavailable or outside its admitted pack")
            return path.resolve()
        manifest = admitted_path(declaration["path"])
        if manifest.parent != Path(element.root).resolve():
            raise CapabilityValidationError("element declaration differs from the admitted registry owner")
        resources = []
        declared_resources = [deepcopy(dict(row)) for row in declaration.get("resources", [])]
        for resource in declared_resources:
            path = admitted_path(resource["path"])
            if path.name != "motion.ts":
                continue
            if path.parent != manifest.parent or resource.get("kind") not in {"implementation", "support"}:
                raise CapabilityValidationError("motion resource is not declared by the same element")
            resources.append({"kind": resource["kind"], "path": str(path),
                              "declared_path": resource["path"], "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
        bound[clip_id] = {"clip_id": clip_id,
                         "element_ref": {"packId": pack.id, "kind": element.kind, "id": element.id},
                         "declaration": {"pack_id": pack.id, "kind": element.kind, "id": element.id,
                                         "pack_root": str(root), "manifest_path": str(manifest),
                                         "resources": declared_resources},
                         "motion_resources": resources}
    return bound


def _prepare_timeline_revision_diff(*, project: str, timeline_ref: str,
                                    before_revision_id: str, after_revision_id: str,
                                    _client: Any) -> dict[str, Any]:
    """Compile two exact immutable authoring closures for admitted diff.

    This is an SDK preparation seam, not a public caller-snapshot port. The
    action remains fail-closed until its declared host-owned consumer is wired.
    """
    from copy import deepcopy

    from astrid.sdk.remote import RemoteTimelines
    for name, value in (("project", project), ("timeline_ref", timeline_ref),
                        ("before_revision_id", before_revision_id),
                        ("after_revision_id", after_revision_id)):
        if not isinstance(value, str) or not value.strip():
            raise CapabilityValidationError(f"revision diff requires explicit {name}")
    reader = RemoteTimelines(_client)
    sides = {}
    scope = None
    for side, revision in (("before", before_revision_id), ("after", after_revision_id)):
        opened = reader.open_bundle(project, timeline_ref, revision_id=revision)
        data = opened.data if opened.ok else None
        if not isinstance(data, Mapping) or not isinstance(data.get("bundle"), Mapping):
            raise CapabilityValidationError(f"cannot read exact {side} revision for diff")
        bundle = data["bundle"]
        parent = bundle.get("base_parent")
        current_scope = (data.get("project_id"), data.get("timeline_id"))
        if (not all(isinstance(value, str) and value for value in current_scope)
                or data.get("revision_id") != revision
                or bundle.get("project_id") != current_scope[0]
                or bundle.get("timeline_id") != current_scope[1]
                or not isinstance(parent, Mapping) or parent.get("revision_id") != revision
                or not isinstance(parent.get("content_digest"), str)
                or re.fullmatch(r"[0-9a-f]{64}", parent["content_digest"].removeprefix("sha256:")) is None
                or len(parent["content_digest"].removeprefix("sha256:")) != 64
                or (scope is not None and scope != current_scope)):
            raise CapabilityValidationError("revision diff returned a foreign revision/project/timeline binding")
        scope = current_scope
        from astrid.packs.rendering.actions.render.managed_timeline import (
            _project_exact_parent_head,
        )
        parent_row, projected, expansion = _project_exact_parent_head(
            client=_client, project_id=current_scope[0], timeline_id=current_scope[1], parent_revision_id=revision)
        if (parent_row.get("content_digest") != parent["content_digest"]
                or not isinstance(getattr(projected, "config", None), Mapping)
                or not isinstance(getattr(projected, "registry", None), Mapping)):
            raise CapabilityValidationError("revision diff projection differs from the exact immutable parent")
        pinned = deepcopy(dict(bundle))
        sides[side] = {"revision_id": revision, "parent_content_digest": parent["content_digest"],
                       "bundle_hash": _expanded_config_hash(pinned), "bundle": pinned,
                       "config": deepcopy(dict(projected.config)), "registry": deepcopy(dict(projected.registry)),
                       "config_hash": _expanded_config_hash(projected.config),
                       "registry_hash": _expanded_config_hash(projected.registry),
                       "expansion": deepcopy(expansion)}
    return {"schema_version": 1, "kind": "astrid.timeline_revision_diff.v1",
            "project_id": scope[0], "timeline_id": scope[1], **sides}


def _render_streaming_memory_budget_bytes() -> int:
    """Return the owner streaming allocation render admission grants.

    Admission is the only reader: the admitted value travels to the Remotion
    renderer in its backend namespace (see ``_with_admitted_streaming_budget``)
    and the renderer streams with nothing else, so the charge and the render
    always agree.
    """

    raw = os.environ.get("ASTRID_REMOTION_STREAM_MEMORY_BUDGET_BYTES", "0")
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise CapabilityValidationError(
            "invalid owner streaming memory allocation"
        ) from exc


def _with_admitted_streaming_budget(
    inputs: Mapping[str, Any], budget: int
) -> dict[str, Any]:
    """Return render inputs whose Remotion namespace carries only ``budget``."""

    updated = dict(inputs)
    backend_config = updated.get("backend_config")
    if isinstance(backend_config, str):
        try:
            backend_config = json.loads(backend_config)
        except ValueError:
            pass
    if backend_config is not None and not isinstance(backend_config, Mapping):
        # An opaque value could smuggle an unadmitted budget past admission.
        raise CapabilityValidationError("rendering.render backend_config must be a JSON object")
    config = {str(key): value for key, value in (backend_config or {}).items()}
    raw_namespace = config.get("rendering.remotion")
    if raw_namespace is not None and not isinstance(raw_namespace, Mapping):
        raise CapabilityValidationError(
            "rendering.render backend_config['rendering.remotion'] must be an object"
        )
    namespace = dict(raw_namespace or {})
    namespace.pop("streaming_memory_budget_bytes", None)
    if budget > 0:
        namespace["streaming_memory_budget_bytes"] = int(budget)
    if namespace or raw_namespace is not None:
        config["rendering.remotion"] = namespace
    if config or backend_config is not None:
        updated["backend_config"] = config
    return updated


def _assert_render_disk_preflight(
    storage_estimate: Mapping[str, Any],
    *,
    volume: str | None = None,
) -> None:
    """Fail fast when the scratch volume cannot hold the render's envelope.

    The envelope is the admitted scratch plus output estimate, the same pair
    the Runtime and the pack host enforce. Checking it at admission turns a
    mid-render ENOSPC into an immediate, actionable error.
    """

    if "frame_sequence_bytes" not in storage_estimate:
        # Only the managed render estimate carries this model.
        return
    target = volume or tempfile.gettempdir()
    scratch_bytes = int(storage_estimate.get("estimated_scratch_bytes") or 0) or (
        int(storage_estimate["frame_sequence_bytes"])
        or int(storage_estimate.get("alpha_frame_working_bytes", 0))
    )
    output_bytes = int(storage_estimate["estimated_output_bytes"])
    required = scratch_bytes + output_bytes
    free = int(shutil.disk_usage(target).free)
    if required <= free:
        return
    frames = int(storage_estimate["duration_frames"])
    width = int(storage_estimate.get("width") or 0)
    height = int(storage_estimate.get("height") or 0)
    if storage_estimate.get("review_render"):
        options = "this is already a review render; render a shorter timeline or free disk space"
    else:
        options = "for a preview, render a review (640x360); or render a shorter timeline"
    breakdown: dict[str, int] = {}
    for key in (
        "estimated_scratch_bytes",
        "estimated_output_bytes",
        "estimated_total_bytes",
        "managed_input_bytes",
        "managed_entry_bytes",
        "effect_asset_bytes",
        "snapshot_bytes",
        "audio_pcm_working_bytes",
        "inline_audio_mix_working_bytes",
        "frame_sequence_bytes",
        "alpha_frame_working_bytes",
        "encoded_working_copy_bytes",
        "staged_output_bytes",
        "phase_working_bytes",
        "base_bytes",
        "peak_before_guard_bytes",
        "operational_guard_bytes",
        "remotion_runtime_workspace_bytes",
        "streaming_memory_budget_bytes",
        "streaming_memory_required_bytes",
    ):
        if key not in storage_estimate:
            continue
        value = storage_estimate[key]
        if isinstance(value, bool):
            continue
        if not isinstance(value, int):
            try:
                value = int(value)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
        breakdown[key] = int(value)
    breakdown.setdefault("estimated_scratch_bytes", scratch_bytes)
    breakdown.setdefault("estimated_output_bytes", output_bytes)
    breakdown.setdefault("estimated_total_bytes", required)
    breakdown_text = ", ".join(
        f"{key}={value}" for key, value in breakdown.items()
    )
    mode_suffix = ""
    if "frame_scratch_mode" in storage_estimate:
        mode_suffix = f" frame_scratch_mode={storage_estimate['frame_scratch_mode']}."
    details: dict[str, Any] = {
        "breakdown": dict(breakdown),
        "required_bytes": required,
        "free_bytes": free,
        "scratch_bytes": scratch_bytes,
        "output_bytes": output_bytes,
    }
    if "streams_frames" in storage_estimate:
        details["streams_frames"] = bool(storage_estimate["streams_frames"])
    if "frame_scratch_mode" in storage_estimate:
        details["frame_scratch_mode"] = str(storage_estimate["frame_scratch_mode"])
    raise CapabilityPreconditionError(
        f"rendering.render needs about {required / _GIB:.2f} GiB of scratch and output for "
        f"{frames} frames at {width}x{height}, but only {free / _GIB:.2f} GiB is free on "
        f"{target}.{mode_suffix} Breakdown (bytes): {breakdown_text}. "
        f"Options: {options}; or free disk space, or point TMPDIR at a larger "
        "volume before the pack host starts.",
        details=details,
    )


def _render_reuse_toolchain_digest() -> str | None:
    """Measure the local render code and pinned Remotion dependency graph."""
    root = Path(__file__).resolve().parents[2]
    remotion = root / "remotion"
    remotion_parts = (
        "src", "public", "scripts", "patches", "package.json", "package-lock.json",
        "tsconfig.json", "remotion.config.ts", "webpack-alias.mjs",
        "native-scene.mjs", "timeline-composition-legacy-loader.cjs",
        "stream-frames.ts", "pcm-aac-stitch.ts",
    )
    if any(not (remotion / part).exists() for part in remotion_parts):
        return None
    try:
        from astrid.core.execution.generic_host import (
            _source_digest,
            source_checkout_closure_digest,
            source_checkout_digest,
        )
        binaries = {name: shutil.which(name) for name in ("ffmpeg", "ffprobe")}
        binaries["node"] = os.environ.get("ASTRID_NODE_EXECUTABLE") or shutil.which("node")
        parts = {
            "pack_source": source_checkout_digest(root),
            "core_source": source_checkout_closure_digest(root),
            "remotion": {part: _source_digest(remotion / part) for part in remotion_parts},
            "validated_runtime": os.environ.get("ASTRID_REMOTION_VALIDATION_SHA256"),
            "external_tools": {
                name: _source_digest(Path(path).resolve()) if path else None
                for name, path in binaries.items()
            },
        }
    except (OSError, ValueError):
        return None
    return "sha256:" + hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()


def _reject_uncaptured_legacy_theme(snapshot, values):
    """A runtime theme file is not part of the verified legacy canvas fact."""
    if values.get('theme') in (None, ''):
        return
    expansion = snapshot.expansion if isinstance(snapshot.expansion, Mapping) else {}
    if any(isinstance(row, Mapping) and row.get('source') == 'legacy-render-resolved'
           for row in expansion.get('placement_migrations', [])):
        raise CapabilityValidationError(
            'timeline output canvas is unresolved for the supplied runtime theme; '
            'its theme_path is not part of the verified legacy canvas context')


def _prepare_clip_render_inputs(
    inputs: Mapping[str, Any], *, project: str | None, client: Any,
    project_root: str | Path | None = None,
    _frozen: tuple[Mapping[str, Any], Mapping[str, Any]] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    from astrid.packs.rendering.actions.render.managed_timeline import resolve_managed_render_snapshot
    from astrid.packs.rendering.actions.render.task_adapter import (
        CLIP_QUALITIES, RenderExportRefused, clip_renders_in_pack_runner, select_clip,
    )

    if client is None:
        raise CapabilityInvocationError("clip rendering requires a connected Runtime")
    if set(inputs) - {"clip", "timeline_ref", "expected_version", "quality"}:
        raise CapabilityValidationError("clip rendering cannot use film export options")
    quality = inputs.get("quality", "full")
    if quality not in CLIP_QUALITIES:
        raise CapabilityValidationError("clip render quality must be full or preview")
    clip_id = inputs.get("clip")
    if not isinstance(clip_id, str) or not clip_id.strip():
        raise CapabilityValidationError("clip must be a non-empty ID")
    version = inputs.get("expected_version")
    if version is not None and (type(version) is not int or version < 1):
        raise CapabilityValidationError("expected_version must be a positive integer")
    try:
        if _frozen is None:
            scope = client.timelines.resolve_scope(project, inputs.get("timeline_ref"))
            if not scope.ok or not isinstance(scope.data, Mapping):
                raise CapabilityPreconditionError(scope.error.message)
            snapshot = resolve_managed_render_snapshot(
                project_ref=scope.data["project_ref"], timeline_ref=scope.data["timeline_ref"],
                expected_version=version, client=client,
            )
            config, registry, authority = snapshot.config, snapshot.registry, snapshot.authority()
        else:
            # Private Runtime-host entry: these are the store's frozen bytes,
            # never fields accepted by the HTTP request or SDK action inputs.
            snapshot_value, authority = _frozen
            config, registry = snapshot_value.get("config"), snapshot_value.get("registry")
            if (not isinstance(config, Mapping) or not isinstance(registry, Mapping)
                    or authority.get("project_id") != project
                    or not authority.get("parent_revision_id")
                    or not authority.get("parent_content_digest")):
                raise CapabilityValidationError("clip rendering requires a frozen Runtime revision")
            authority = dict(authority)
        clip = select_clip(config, clip_id)
    except (ValueError, RenderExportRefused) as exc:
        raise CapabilityValidationError(str(exc)) from exc
    ref = clip.get("elementRef")
    owner = ref.get("packId") if isinstance(ref, Mapping) else None
    if not isinstance(owner, str) or not owner:
        raise CapabilityValidationError(
            "clip must name a renderer-owned element; use timelines show --clip "
            "or timelines render --range for native clips"
        )
    from astrid.core.foundation.paths import REPO_ROOT
    from astrid.core.pack.discovery import discover_pack_metadata
    from astrid.core.pack.identity import pack_digest

    root = Path(project_root).expanduser().resolve() if project_root is not None else REPO_ROOT
    discovered = [row for row in discover_pack_metadata(project_root=root)
                  if row.id == owner and row.source_kind in {"source", "local"}]
    if len(discovered) != 1:
        raise CapabilityValidationError(f"clip renderer owner {owner!r} is not an admitted source pack")
    # Resolved renderer eligibility, before any task is admitted: an admitted
    # pack is not enough, since a browser-rendered element has no pack runner and
    # would otherwise be admitted and only fail later inside the render.
    try:
        pack_runner = clip_renders_in_pack_runner(config, clip)
    except Exception as exc:  # noqa: BLE001 - an unresolvable renderer is never an eligible one
        raise CapabilityValidationError(f"clip renderer cannot be resolved: {exc}") from exc
    if not pack_runner:
        raise CapabilityValidationError(
            "clip is rendered in the browser and has no renderer-owned copy; "
            "use timelines show --clip or timelines render --range"
        )
    return {
        "clip": clip_id, "quality": quality, "renderer_pack": owner,
        "renderer_pack_digest": pack_digest(discovered[0].pack_dir),
        "timeline_snapshot": {"config": dict(config), "registry": dict(registry)},
        "timeline_authority": authority,
    }, authority


def _verified_clip_outputs(client: Any, task: Mapping[str, Any], ports: set[str]):
    """Read only successful fenced task associations, never a mutable local cache."""
    if task.get("state") not in {"completed", "succeeded"}:
        return None
    task_id = str(task.get("task_id") or task.get("id") or "")
    attempt = task.get("attempt_id")
    if not task_id or not attempt:
        return None
    rows, error = _read_task_managed_outputs(client, task_id)
    if error is not None:
        raise CapabilityInvocationError("cannot read clip output associations")
    found = {}
    for row in rows or []:
        if not isinstance(row, Mapping) or row.get("output_port") not in ports:
            continue
        port = row["output_port"]
        if port in found or row.get("attempt_id") != attempt:
            return None
        digest = str(row.get("digest") or row.get("object_id") or "")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            return None
        try:
            data = client.media.read_bytes(digest)
        except Exception as exc:
            if isinstance(exc, (FileNotFoundError, OSError)) or getattr(exc, "code", None) in {"not_found", "object_not_found"}:
                return None
            raise
        if hashlib.sha256(data).hexdigest() != digest[7:]:
            return None
        size = row.get("size", row.get("size_bytes"))
        if size is not None and len(data) != size:
            return None
        found[port] = (dict(row), data)
    return found if set(found) == ports else None


def lookup_clip_copy(client: Any, *, project: str, timeline_id: str, clip_id: str,
                     render_identity: str, quality: str = "full") -> dict[str, Any] | None:
    """Select the newest admitted usable copy of this quality; fence late completions.

    A receipt naming no render identity can never be an approved copy, so it is
    never selected: nothing could bind or declare it.
    """
    from astrid.packs.rendering.actions.render.task_adapter import CLIP_COPY_CAPABILITY, CLIP_QUALITIES
    from astrid.sdk.pagination import paged_rows

    if quality not in CLIP_QUALITIES:
        raise CapabilityValidationError("clip render quality must be full or preview")
    rows = paged_rows(client.tasks.list, project, limit=50)
    if rows is None:
        raise CapabilityInvocationError("cannot list Runtime clip tasks")
    candidates = []
    for row in rows:
        if not isinstance(row, Mapping) or row.get("capability_id") != CLIP_COPY_CAPABILITY:
            continue
        spec = task_executable_spec(row)
        values = spec.get("inputs") if isinstance(spec, Mapping) else None
        authority = values.get("timeline_authority") if isinstance(values, Mapping) else None
        if not isinstance(authority, Mapping) or authority.get("timeline_id") != timeline_id or values.get("clip") != clip_id:
            continue
        if values.get("quality", "full") != quality:
            continue
        candidates.append((row, values, authority))
    candidates.sort(key=lambda item: (
        int(item[2].get("config_version") or 0), str(item[0].get("created_at") or ""),
        str(item[0].get("task_id") or item[0].get("id") or ""),
    ), reverse=True)
    for index, (row, values, _) in enumerate(candidates):
        identity = values.get("expected_identity")
        if not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{64}", identity):
            continue
        # A newer admission of a different identity fences out an old result
        # that had not yet settled; an already settled earlier copy survives failure.
        # The identity being asked for is current whatever was admitted between
        # (A to B to A): equal identity is equal content, so it is never stale.
        if identity != render_identity and any(
                other_values.get("expected_identity") != identity
                and str(other.get("created_at") or "") < str(row.get("updated_at") or "")
                for other, other_values, _ in candidates[:index]):
            continue
        outputs = _verified_clip_outputs(client, row, {"clip_copy", "contact_sheet"})
        if outputs is not None:
            return {"task": row, "outputs": outputs, "current": identity == render_identity,
                    "render_identity": identity}
    return None


def _declared_clip_copy(copy: Mapping[str, Any], checked_identity: str) -> tuple[dict[str, Any], str]:
    """Declare the settled copy and its status from the receipt that verified it."""
    from astrid.packs.rendering.actions.render.task_adapter import (
        RenderExportRefused,
        clip_copy_status,
        declare_clip_copy,
    )

    # Only the settled receipt declares an approved copy: the verified
    # ``clip_copy`` digest is the managed copy and the task's own saved-revision
    # authority is what its binding names.
    task = copy["task"]
    values = task_executable_spec(task)["inputs"]
    authority = values["timeline_authority"]
    row = copy["outputs"]["clip_copy"][0]
    try:
        declared = declare_clip_copy(
            identity=copy["render_identity"], authority=authority, clip_id=values["clip"],
            copy_digest=str(row.get("digest") or row["object_id"]),
            task_id=str(task.get("task_id") or task.get("id") or ""), attempt_id=task.get("attempt_id"))
        status = clip_copy_status(
            declared, timeline_id=authority["timeline_id"], revision_id=authority["parent_revision_id"],
            clip_id=values["clip"], render_identity=checked_identity)
    except RenderExportRefused as exc:
        raise CapabilityInvocationError(str(exc)) from exc
    return declared, status


def _clip_copy_result(client: Any, project: str, copy: Mapping[str, Any], *, reused: bool,
                      checked_identity: str, materialize: bool = True) -> InvocationResult:
    from astrid.packs.rendering.actions.render.task_adapter import (
        CLIP_COPY_CAPABILITY,
        CLIP_OUTPUTS,
    )
    from astrid.sdk.media_handles import _view_root, save_media

    task = copy["task"]
    declared, status = _declared_clip_copy(copy, checked_identity)
    outputs = {"current": copy["current"], "render_identity": copy["render_identity"], "reused": reused,
               "managed_copy": declared, "copy_status": status}
    rows = []
    for port, (row, _) in copy["outputs"].items():
        digest = str(row.get("digest") or row["object_id"])
        if materialize:
            path = save_media(client, digest, _view_root(project) / (digest[7:] + "-" + CLIP_OUTPUTS[port]),
                              overwrite=True, project=project)
            outputs[port] = str(path)
            rows.append({**row, "path": str(path)})
        else:
            outputs[port] = digest
            rows.append(dict(row))
    outputs["managed_outputs"] = rows
    return InvocationResult(
        capability_id=CLIP_COPY_CAPABILITY, capability_type="executor", native_kind="executor",
        ok=True, outputs=outputs, raw_result={"state": "completed"},
        run_id=task.get("run_id"), kernel_run_id=task.get("run_id"),
        kernel_task_id=task.get("task_id") or task.get("id"), kernel_attempt_id=task.get("attempt_id"),
    )


def _invoke_clip_render(client: Any, *, inputs: Mapping[str, Any], project: str | None,
                        wait: bool, timeout_seconds: float, poll_seconds: float,
                        idempotency_key: str | None,
                        project_root: str | Path | None = None,
                        _frozen: tuple[Mapping[str, Any], Mapping[str, Any]] | None = None,
                        _invoke: Any = None, _materialize: bool = True,
                        _check_wait: bool = True, _lookup_only: bool = False) -> InvocationResult:
    from astrid.packs.rendering.actions.render.task_adapter import (
        CLIP_CHECK_CAPABILITY,
        CLIP_COPY_CAPABILITY,
    )

    frozen, authority = _prepare_clip_render_inputs(
        inputs, project=project, client=client, project_root=project_root, _frozen=_frozen,
    )
    invoke_stage = _invoke or _invoke_internal_result
    project = authority["project_id"]
    options = dict(kind="executor", client=client, project=project, project_root=project_root,
                   timeout_seconds=timeout_seconds, poll_seconds=poll_seconds,
                   read_managed_outputs=True)
    check = invoke_stage(CLIP_CHECK_CAPABILITY, inputs=frozen, wait=_check_wait,
                         idempotency_key=idempotency_key + ":check" if idempotency_key else None,
                         **options)
    if not check.ok:
        return check
    result = client.tasks.show(check.kernel_task_id)
    task = result.data if hasattr(result, "data") else result
    if not _check_wait and isinstance(task, Mapping) and task.get("state") not in {"completed", "succeeded"}:
        return check
    verified = _verified_clip_outputs(client, task, {"clip_identity"}) if isinstance(task, Mapping) else None
    if verified is None:
        raise CapabilityInvocationError("clip check did not settle a verified identity")
    checked = json.loads(verified["clip_identity"][1])
    identity = checked.get("identity") if isinstance(checked, Mapping) else None
    if (not isinstance(identity, str) or not re.fullmatch(r"[0-9a-f]{64}", identity)
            or checked.get("quality", "full") != frozen["quality"]):
        raise CapabilityInvocationError("invalid checked clip render identity")
    lookup = dict(project=project, timeline_id=authority["timeline_id"],
                  clip_id=frozen["clip"], render_identity=identity, quality=frozen["quality"])
    copy = lookup_clip_copy(client, **lookup)
    if copy is not None and (copy["current"] or _lookup_only):
        return _clip_copy_result(client, project, copy, reused=True, checked_identity=identity,
                                 materialize=_materialize)
    if _lookup_only:
        return check
    rendered = invoke_stage(
        CLIP_COPY_CAPABILITY, inputs={**frozen, "expected_identity": identity},
        wait=wait, idempotency_key=idempotency_key + ":copy" if idempotency_key else None,
        **options,
    )
    if not rendered.ok or (not wait and (_materialize or rendered.raw_result.get("state") not in {"completed", "succeeded"})):
        return rendered
    copy = lookup_clip_copy(client, **lookup)
    if copy is None or not copy["current"]:
        raise CapabilityInvocationError("clip completion is no longer current or its copy is missing")
    return _clip_copy_result(client, project, copy, reused=False, checked_identity=identity,
                             materialize=_materialize)


#: Automatic element previews render only this quality; full-quality copies stay
#: a deliberate browser request.
ELEMENT_PREVIEW_QUALITY = "preview"


def _host_clip_stage(submit: Any):
    """Turn one host-owned task admission into a stage the shared path drives."""
    def invoke_stage(capability_id, *, inputs, idempotency_key, **_):
        task = submit(capability_id, inputs, idempotency_key)
        state = task["state"]
        return InvocationResult(
            capability_id=capability_id, capability_type="executor", native_kind="executor",
            ok=state not in {"failed", "cancelled"}, raw_result=task,
            kernel_task_id=task["task_id"], kernel_run_id=task["run_id"],
            kernel_attempt_id=task.get("attempt_id"),
            error=task.get("result") if state in {"failed", "cancelled"} else None,
        )
    return invoke_stage


def _host_clip_step(client: Any, *, snapshot: Mapping[str, Any], authority: Mapping[str, Any],
                    clip: str, quality: str, idempotency_key: str, submit: Any,
                    project_root: str | Path | None = None, lookup_only: bool = False):
    """Advance the shared frozen check/copy path one step and read its evidence."""
    result = _invoke_clip_render(
        client, inputs={"clip": clip, "quality": quality}, project=authority["project_id"], wait=False,
        timeout_seconds=1, poll_seconds=1, idempotency_key=idempotency_key,
        project_root=project_root, _frozen=(snapshot, authority), _invoke=_host_clip_stage(submit),
        _materialize=False, _check_wait=False, _lookup_only=lookup_only,
    )
    task = client.tasks.show(result.kernel_task_id)
    outputs = result.outputs.get("managed_outputs")
    copy = ({"task_id": result.kernel_task_id, "attempt_id": result.kernel_attempt_id,
             "current": result.outputs["current"], "render_identity": result.outputs["render_identity"],
             "managed_copy": result.outputs["managed_copy"], "copy_status": result.outputs["copy_status"],
             "outputs": {row["output_port"]: dict(row) for row in outputs}} if outputs else None)
    complete = copy is not None or (lookup_only and task["state"] in {"completed", "succeeded"})
    return {"project_id": authority["project_id"], "timeline_id": authority["timeline_id"],
            "revision_id": authority["parent_revision_id"], "clip": clip,
            "phase": "complete" if complete else ("check" if result.capability_id == "rendering.clip_check" else "copy"),
            "task": task, "copy": copy}


def invoke_host_clip_render(client: Any, *, snapshot: Mapping[str, Any],
                            authority: Mapping[str, Any], clip: str, submit: Any,
                            idempotency_key: str, lookup_only: bool = False,
                            project_root: str | Path | None = None,
                            quality: str = "full") -> dict[str, Any]:
    """Advance one browser request through the SDK's fenced clip orchestration.

    Runtime supplies the snapshot and the authenticated task-admission callback.
    No stage waits while its SQLite writer is held. Repeating the request uses
    the same durable check/copy tasks, including after a disconnect or restart.
    A settled copy is returned as one declared managed copy (``managed_copy``,
    carrying its copy binding) with the status that binding has for the
    requested saved revision (``copy_status``: current or stale).
    """
    return _host_clip_step(
        client, snapshot=snapshot, authority=authority, clip=clip, quality=quality,
        idempotency_key=idempotency_key, submit=submit, project_root=project_root,
        lookup_only=lookup_only,
    )


def host_clip_preview_eligible(*, clip: Mapping[str, Any], snapshot: Mapping[str, Any]) -> bool:
    """Resolved renderer eligibility of one frozen element clip, for Runtime's scheduler.

    ``snapshot`` is the frozen config without its clips plus its registry, as
    Runtime sees it. Only a clip whose resolved renderer is a pack runner is
    eligible; a browser-rendered element, an unresolved element or renderer
    raises or answers False, and Runtime schedules no task for it.
    """
    from astrid.packs.rendering.actions.render.task_adapter import (
        RenderExportRefused, clip_renders_in_pack_runner, select_clip,
    )

    config = {key: value for key, value in snapshot.items() if key != "registry"}
    config["clips"] = [clip]
    try:
        select_clip(config, clip.get("id"))
    except RenderExportRefused:
        return False  # a native clip has no renderer-owned copy
    ref = clip.get("elementRef")
    if not isinstance(ref, Mapping) or not isinstance(ref.get("packId"), str) or not ref["packId"]:
        return False  # a live clip names no renderer-owned element
    return clip_renders_in_pack_runner(config, clip)


def invoke_host_clip_preview(client: Any, *, snapshot: Mapping[str, Any],
                             authority: Mapping[str, Any], clip: str, quality: str,
                             admission_key: str, submit: Any) -> dict[str, Any]:
    """Advance one automatic element preview Runtime scheduled after a commit.

    This preview-only entry sits beside the browser entry on the same frozen
    check/copy path: it admits the preview quality the edit asks for and can
    never admit a full-quality copy, a film export or a paid or remote target
    on its own. An already current preview copy of the same identity is reused
    rather than rendered again, and the identity Runtime admitted under keeps a
    repeated or restarted request on the same durable tasks.
    """
    if quality != ELEMENT_PREVIEW_QUALITY:
        raise CapabilityValidationError("automatic element previews admit preview quality only")
    if not isinstance(admission_key, str) or not admission_key.strip():
        raise CapabilityValidationError("automatic element previews require their admission key")
    return _host_clip_step(
        client, snapshot=snapshot, authority=authority, clip=clip, quality=quality,
        idempotency_key=admission_key, submit=submit,
    )


def _prepare_managed_render_inputs(
    inputs: Mapping[str, Any] | None,
    *,
    project: str | None,
    _client: Any | None = None,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Select admitted file inputs or resolve a canonical render snapshot.

    Snapshot bytes remain in the admission envelope until the generic host
    materializes them beneath the assigned attempt.
    """

    values = dict(inputs or {})
    from astrid.packs.rendering.actions.render.remote_render import (
        RenderDestinationRefused,
        prepare_remote_render,
        resolve_render_destination,
    )

    # The optional destination is independent of the renderer selector. Resolve
    # it first so an unsupported placement refuses before any snapshot read,
    # transfer or spend.
    try:
        destination = resolve_render_destination(values.pop("destination", None))
    except RenderDestinationRefused as exc:
        raise CapabilityValidationError(str(exc), details=exc.details) from exc
    values["destination"] = destination
    if values.get("render_window") is not None:
        raise CapabilityValidationError(
            "render_window is admission-owned; pass range as timeline seconds"
        )
    if _validate_render_input_mode(values):
        if values.get("range") is not None:
            raise CapabilityValidationError(
                "range requires managed timeline_ref mode so bounds can be checked against the pinned timeline"
            )
        # File mode carries existing CAS descriptors unchanged. Never open
        # these JSON inputs here or derive read authority from their contents;
        # declared file admission and host materialization own those bytes.
        from astrid.core.execution.managed_inputs import managed_file_digest

        for name in ("timeline", "assets_registry"):
            if values.get(name) in (None, ""):
                continue
            try:
                managed_file_digest(values[name], name)
            except ValueError as exc:
                raise CapabilityValidationError(str(exc)) from exc
        _validate_explicit_render_profile(values.get("profile"))
        _audio_only_bounce(values)
        values.pop("timeline_ref", None)
        if destination != "local":
            raise CapabilityValidationError(
                f"destination {destination!r} requires a frozen canonical timeline snapshot; "
                "render timeline_ref mode, or render locally"
            )
        return values, None
    bounce = _audio_only_bounce(values)
    timeline_ref = values.get("timeline_ref")
    expected_version = values.get("expected_version")
    if _client is not None:
        timeline_service = getattr(_client, "timelines", None)
        resolver = getattr(timeline_service, "resolve_scope", None)
        if callable(resolver):
            scope = resolver(project, timeline_ref)
            if not scope.ok or not isinstance(scope.data, Mapping):
                error = scope.error
                raise CapabilityPreconditionError(error.message)
            project = scope.data.get("project_ref") or project
            timeline_ref = scope.data.get("timeline_ref") or timeline_ref
            values["timeline_ref"] = timeline_ref
        elif timeline_ref in (None, ""):
            # Keep direct unit-test/older-client compatibility while all
            # connected RemoteAstridClient instances use the shared resolver.
            if project is None or not str(project).strip():
                project = _runtime_selected_project(_client)
            if project is None:
                raise CapabilityPreconditionError(
                    "no current project is selected; pass --project <project> or "
                    "select a current project in the workspace runtime"
                )
            shown = _client.projects.show(str(project))
            if not shown.ok:
                error = shown.error
                raise CapabilityPreconditionError(error.message)
            project_row = shown.data
            metadata = project_row.get("metadata") if isinstance(project_row, Mapping) else None
            default_ref = metadata.get("default_timeline_id") if isinstance(metadata, Mapping) else None
            if default_ref in (None, ""):
                raise CapabilityPreconditionError(
                    f"project {project!r} has no configured default canonical timeline; "
                    "pass a timeline ref or set metadata.default_timeline_id",
                )
            timeline_ref = str(default_ref)
            values["timeline_ref"] = timeline_ref
    if timeline_ref in (None, ""):
        raise CapabilityValidationError(
            "rendering.render requires timeline=<admitted Runtime file> or "
            "timeline_ref=<runtime timeline slug/UUID/ULID>"
        )
    if values.get("assets_registry") not in (None, ""):
        raise CapabilityValidationError(
            "assets_registry cannot be overridden with timeline_ref; the canonical timeline "
            "registry is pinned with the snapshot"
        )
    if project is None or not str(project).strip():
        raise CapabilityValidationError("rendering.render timeline_ref requires project=<slug>")
    if not isinstance(timeline_ref, str) or not timeline_ref.strip():
        raise CapabilityValidationError("timeline_ref must be a non-empty slug, UUID, or ULID")
    if expected_version is not None and (
        isinstance(expected_version, bool)
        or not isinstance(expected_version, int)
        or expected_version < 1
    ):
        raise CapabilityValidationError("expected_version must be a positive integer")
    _validate_explicit_render_profile(values.get("profile"))
    from astrid.packs.rendering.actions.render.managed_timeline import (
        ManagedRenderValidationError,
        _runtime_snapshot_registry,
        resolve_managed_render_snapshot,
        validate_managed_render_snapshot,
    )

    if _client is None:
        raise CapabilityInvocationError(
            "explicit generated runtime client is required for managed render admission"
        )
    try:
        authoring_preview = values.pop("authoring_preview", None)
        snapshot = resolve_managed_render_snapshot(
            project_ref=str(project),
            timeline_ref=timeline_ref.strip(),
            expected_version=expected_version,
            client=_client,
            candidate_preview=authoring_preview is not None,
        )
        if authoring_preview is not None:
            if not isinstance(authoring_preview, Mapping):
                raise ValueError("authoring_preview must be a frozen candidate artifact")
            from .authoring_render_preview import candidate_preview_snapshot

            snapshot = candidate_preview_snapshot(
                authoring_preview, snapshot=snapshot, client=_client
            )
        _reject_uncaptured_legacy_theme(snapshot, values)
        # `resolve_managed_render_snapshot` returned this graph only after
        # reading and validating the exact typed parent -> shot -> internal
        # revision closure. Preserve that producer proof across the ordinary
        # managed-render snapshot boundary. Unpublished candidate exports are
        # not certified by this saved-revision path.
        host_transition_contract = (
            "runtime-parent-closure/v1"
            if authoring_preview is None
            and isinstance(snapshot.composition_graph, Mapping)
            and isinstance(snapshot.expansion, Mapping)
            and snapshot.expansion.get("canonical") is True
            else None
        )
        child_records: list[dict[str, Any]] = []
        review_shots: list[dict[str, Any]] = []
        review_phrases: list[dict[str, Any]] = []
        shot_occurrences: list[dict[str, Any]] = []
        shot_records: dict[tuple[str, str], dict[str, Any]] = {}
        review_bindings: dict[tuple[str, str], list[dict[str, Any]]] = {}
        from .remote import RemoteShots
        raw_clips = snapshot.config.get("clips", [])
        canonical_expansion = snapshot.expansion if isinstance(snapshot.expansion, Mapping) and snapshot.expansion.get("canonical") is True else None
        if canonical_expansion is not None:
            for shot in canonical_expansion.get("shots", []):
                if not isinstance(shot, Mapping) or not isinstance(shot.get("shot_id"), str):
                    continue
                shot_id = str(shot["shot_id"])
                revision_id = shot.get("revision_id")
                if not isinstance(revision_id, str) or not revision_id:
                    raise CapabilityValidationError(
                        f"canonical shot {shot_id!r} has no immutable revision identity"
                    )
                shot_key = (shot_id, revision_id)
                bindings = [dict(item) for item in shot.get("text_bindings", []) if isinstance(item, Mapping)]
                if values.get("review") is True:
                    verified_bindings = []
                    text_reader = getattr(_client, "shots", None)
                    if not callable(getattr(text_reader, "_text_binding_content", None)):
                        text_reader = RemoteShots(_client)
                    for binding in bindings:
                        if binding.get("kind") != "voiceover_script":
                            verified_bindings.append(binding)
                            continue
                        verified = text_reader._text_binding_content(binding)
                        if not verified.ok:
                            message = getattr(verified.error, "message", "pinned narration could not be verified")
                            raise CapabilityValidationError(str(message))
                        verified_bindings.append(dict(verified.data))
                    bindings = verified_bindings
                shot_records[shot_key] = {
                    "shot_id": shot_id,
                    "revision_id": revision_id,
                    "name": str(shot.get("name") or shot_id),
                    "version": revision_id,
                    "text_bindings": [{key: value for key, value in binding.items() if key != "text"} for binding in bindings],
                }
                review_bindings[shot_key] = bindings
            for occurrence in canonical_expansion.get("occurrences", []):
                if not isinstance(occurrence, Mapping):
                    continue
                shot_id = occurrence.get("shot_id")
                revision_id = occurrence.get("revision_id")
                occurrence_id = occurrence.get("occurrence_id")
                if (not isinstance(shot_id, str) or not isinstance(revision_id, str)
                        or not isinstance(occurrence_id, str)):
                    continue
                shot_key = (shot_id, revision_id)
                name = str(shot_records.get(shot_key, {}).get("name") or occurrence.get("name") or shot_id)
                at = float(occurrence.get("at", float(occurrence.get("at_ms", 0)) / 1000.0))
                hold = float(occurrence.get("hold", float(occurrence.get("duration_ms", 0)) / 1000.0))
                shot_occurrences.append({
                    "shot_occurrence_id": occurrence_id,
                    "shot_id": shot_id,
                    "name": name,
                    "at": at,
                    "hold": hold,
                    "timeline_document_id": str(occurrence.get("parent_document_id") or snapshot.timeline_id),
                    "source_index": int(occurrence.get("ordinal", len(shot_occurrences))),
                    "output_identity": occurrence.get("output_identity"),
                    "revision_id": revision_id,
                })
                review_shots.append({"shot_id": shot_id, "name": name, "at": at, "hold": hold})
                # The review caption is a phrase at a time, never the whole
                # chapter script: phrases are timed to the VO word timings
                # when present, else split and distributed over the shot.
                from astrid.core.timeline.review_captions import (
                    review_speech_phrases,
                    vo_words_for_occurrence,
                )

                voice_bindings = [
                    binding for binding in review_bindings.get(shot_key, [])
                    if binding.get("kind") == "voiceover_script"
                    and isinstance(binding.get("text"), str) and binding["text"].strip()
                ]
                voice = max(voice_bindings, key=lambda item: int(item.get("head") or 0), default=None)
                review_phrases.extend(review_speech_phrases(
                    occurrence_id=occurrence_id,
                    shot_id=shot_id,
                    shot_start=at,
                    shot_end=at + hold,
                    words=vo_words_for_occurrence(raw_clips, occurrence_id),
                    script_text=voice["text"] if voice is not None else None,
                    binding=voice,
                ))

        if any(
            isinstance(clip, Mapping) and clip.get("clipType") == "shot"
            for clip in raw_clips
        ):
            raise CapabilityValidationError(
                f"canonical timeline {snapshot.timeline_slug!r} contains legacy clipType=shot entries; "
                "migrate the timeline with the offline migration utility before rendering"
            )

        expanded_config, expanded_registry = snapshot.config, snapshot.registry
        # The pure expander can carry the registered id and authored-order
        # occurrence through arbitrary child payloads.  Pin the name here,
        # after reading it from the canonical shot registry; child/caller
        # metadata can never forge review provenance.
        occurrence_names = {
            item["shot_occurrence_id"]: item["name"] for item in shot_occurrences
        }
        for flat_clip in expanded_config.get("clips", []):
            if not isinstance(flat_clip, Mapping):
                continue
            occurrence_id = flat_clip.get("shot_occurrence_id")
            if occurrence_id is None:
                continue
            if occurrence_id not in occurrence_names:
                raise CapabilityValidationError(
                    f"expanded clip {flat_clip.get('id', '?')} has an unknown shot occurrence"
                )
            flat_clip["shot_name"] = occurrence_names[occurrence_id]
        from dataclasses import replace

        expanded_registry = _runtime_snapshot_registry(
            expanded_registry,
            project_ref=str(project),
            client=_client,
            config=expanded_config,
        )
        snapshot = replace(
            snapshot,
            config=expanded_config,
            registry=expanded_registry,
            materialized_registry_hash=_expanded_config_hash(expanded_registry),
            expansion={
                "placement_migrations": list((snapshot.expansion or {}).get('placement_migrations', [])),
                "children": child_records,
                "shots": [shot_records[key] for key in sorted(shot_records)],
                "occurrences": shot_occurrences,
                "expanded_config_hash": _expanded_config_hash(expanded_config),
            },
        )
        if authoring_preview is not None:
            from astrid.core.rendering.project_elements import resolve_project_elements

            config = resolve_project_elements(snapshot.config, project=snapshot.project_id, client=_client)
            snapshot = replace(snapshot, config=config, config_hash=_expanded_config_hash(config))
        validate_managed_render_snapshot(snapshot)
        render_plan = prepare_remote_render(
            snapshot, destination=destination, selector=values.get("selector")
        )
    except RenderDestinationRefused as exc:
        raise CapabilityValidationError(str(exc), details=exc.details) from exc
    except ManagedRenderValidationError as exc:
        raise CapabilityValidationError(str(exc), details=exc.details) from exc
    except ValueError as exc:
        raise CapabilityValidationError(str(exc)) from exc
    if bounce is not None:
        from astrid.core.rendering.profile import resolve_audio_only_profile

        # The bounce's profile is the canonical one of its container, resolved
        # against the pinned timeline, so the range, the output policy and the
        # canvas check all read the same clock a picture render does.
        try:
            values["profile"] = resolve_audio_only_profile(
                snapshot.config,
                snapshot.registry,
                container=bounce,
                requested=values.get("profile"),
            ).to_dict()
        except (TypeError, ValueError) as exc:
            raise CapabilityValidationError(
                f"invalid render profile for an audio-only bounce: {exc}"
            ) from exc
    _validate_managed_speech_inputs(values)
    render_window = None
    requested_range = values.pop("range", None)
    if requested_range is not None:
        from astrid.core.rendering.storage import StorageEstimateError, managed_render_window

        try:
            render_window = managed_render_window(
                snapshot.config, snapshot.registry, requested_range, values.get("profile")
            )
        except (StorageEstimateError, TypeError, ValueError) as exc:
            raise CapabilityValidationError(str(exc)) from exc
    from .managed_transcript import transcript_input_from_snapshot

    try:
        transcript_input = transcript_input_from_snapshot(snapshot.config, snapshot.registry)
    except ValueError as exc:
        raise CapabilityValidationError(str(exc)) from exc
    if transcript_input is not None and any(
        values.get(key) is not None for key in ("speech_annotations", "transcript_annotations", "speech_occurrences")
    ):
        supplied_transcript_digest = values.get("transcript_digest")
        if supplied_transcript_digest != transcript_input["digest"]:
            raise CapabilityValidationError(
                "frozen speech transcript_digest must match config.app.transcript.sha256"
            )
    _validate_managed_profile_theme_compatibility(
        values.get("profile"),
        timeline=snapshot.config,
        registry=snapshot.registry,
        timeline_slug=snapshot.timeline_slug,
    )
    from astrid.core.rendering.output_policy import (
        DEFAULT_RENDER_OUTPUT_NAME,
        RenderOutputPolicyError,
        validate_render_output_policy,
    )

    output_name = values.get("output_name", DEFAULT_RENDER_OUTPUT_NAME)
    if output_name is None:
        output_name = DEFAULT_RENDER_OUTPUT_NAME
    try:
        output_name = validate_render_output_policy(
            output_name,
            timeline=snapshot.config,
            profile=values.get("profile"),
        )
    except RenderOutputPolicyError as exc:
        raise CapabilityValidationError(str(exc), details=exc.details) from exc
    values["output_name"] = output_name
    # Never trust caller-authored review labels: pin registered names alongside the render.
    values.pop("review_context", None)
    # ``review`` still controls only burned-in visual labels.  The occurrence
    # envelope is always pinned at admission for provenance and script maps.
    values["review_context"] = {
        "shots": review_shots,
        "speech": {"status": "projected", "phrases": review_phrases},
        "element_resources": _admitted_timeline_element_resources(snapshot.config),
    }
    authority = snapshot.authority()
    timeline_snapshot = {
        "config": dict(snapshot.config),
        "registry": dict(snapshot.registry),
    }
    if host_transition_contract == "runtime-parent-closure/v1":
        timeline_snapshot["metadata"] = {
            "host_transition_contract": host_transition_contract,
        }
    values.update(
        {
            # The generic host materializes this immutable snapshot below the
            # assigned attempt.  The SDK never writes a project-side render
            # snapshot or hands a project-root locator to a renderer.
            "timeline_snapshot": timeline_snapshot,
            "timeline_authority": authority,
        }
    )
    # Capture the approved render: its explicit destination, the approved
    # worker image and the closed asset list, all bound to the frozen snapshot.
    values["render_destination"] = render_plan.envelope()
    if render_window is not None:
        values["render_window"] = render_window.to_dict()
    # The public selector and CAS guard are admission-only controls. The
    # resolved authority object below is the durable run input/cache identity;
    # do not leak these two controls as undeclared renderer CLI flags.
    values.pop("expected_version", None)
    return values, authority


def preview_managed_render(
    inputs: Mapping[str, Any] | None,
    *,
    project: str | None,
    client: Any = None,
) -> dict[str, Any]:
    """Preview one managed render without admitting it.

    Resolves the frozen snapshot through the same admission path a live render
    uses and returns the destination, renderer, approved worker image and
    closed asset list the host would stage, plus the canonical task identity.
    Read-only: it creates no task, run or transfer, and the renderer stays an
    independent choice from the destination.
    """
    values, authority = _prepare_managed_render_inputs(inputs, project=project, _client=client)
    plan = values.get("render_destination")
    if not isinstance(plan, Mapping):
        # File mode carries no frozen snapshot, so no asset list is captured;
        # the destination stays local and the renderer choice is unchanged.
        plan = {
            "capability_id": "rendering.render",
            "destination": values.get("destination", "local"),
            "renderer": values.get("selector"),
            "image": None,
            "features": [],
            "assets": [],
            "pins": {},
        }
    return {
        **dict(plan),
        "kind": "executor",
        "authority": authority,
    }


def _discover_invocation_manifest_path(
    raw_result: Mapping[str, Any],
    *,
    out: Path | str | None,
) -> str | None:
    manifest_path = _payload_manifest_path(raw_result)
    if manifest_path is not None:
        return manifest_path
    outputs = raw_result.get("outputs")
    if isinstance(outputs, Mapping):
        output_manifest = outputs.get("manifest_path")
        if isinstance(output_manifest, str):
            candidate = Path(output_manifest).expanduser().resolve()
            if candidate.name == "manifest.json" and candidate.is_file():
                return str(candidate)
    roots: list[Path] = []
    for raw in (raw_result.get("run_root"), out):
        if raw in (None, ""):
            continue
        root = Path(str(raw)).expanduser().resolve()
        if root not in roots:
            roots.append(root)
    for root in roots:
        for candidate in (root / "manifest.json", root / "agent-view" / "manifest.json"):
            if candidate.is_file():
                return str(candidate)
    return None


def _cap_filmstrip_cache(raw_result: Mapping[str, Any], *, project: str | None) -> None:
    """Evict least-recently-used visualize captures above the cache cap.

    The capture just produced is protected, and the cap never fails the
    capture itself: a read-only or racing cache directory is left alone.
    """
    from . import visualize_cache

    outputs = raw_result.get("outputs")
    pack_root = outputs.get("pack_root") if isinstance(outputs, Mapping) else None
    if not isinstance(pack_root, str) or not pack_root:
        return
    produced = Path(pack_root)
    base = produced.parent.parent
    try:
        visualize_cache.touch_capture(produced)
        visualize_cache.prune_visualize_cache(base, protect=[produced])
    except (OSError, ValueError):
        return


def _visualize_cache_base(cache_root: Path | str | None = None) -> Path:
    """Return the root that holds every project's visualize captures."""
    if cache_root is not None:
        return Path(cache_root).expanduser().resolve()
    if (runtime_data_root := _runtime_data_root()) is not None:
        return runtime_data_root / "timeline-visualize"
    if platform.system() == "Darwin":
        return Path.home() / "Library" / "Caches" / "Astrid" / "timeline-visualize"
    return Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "astrid" / "timeline-visualize"


def _filmstrip_cache_parent(
    *,
    project: str | None,
    cache_root: Path | str | None = None,
) -> Path:
    """Return the durable, project-namespaced filmstrip cache parent."""
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", str(project or "unscoped")).strip("._") or "unscoped"
    return _visualize_cache_base(cache_root) / slug


def _runtime_data_root() -> Path | None:
    """Return the installation-owned data root used by the neutral runtime."""
    try:
        from .storage_root import resolve_runtime_data_root

        return resolve_runtime_data_root()
    except (ImportError, OSError, ValueError):
        # Older installed Astrid packages have no storage-root composition;
        # retain their cache behavior until the launcher is upgraded.
        return None


# Page files a visualize bundle may carry at its root, in reading order after
# the manifest's primary page: the one-page overview, motion sheets, then the
# numbered filmstrip pages.  Frames and input bands are evidence, not pages.
_FILMSTRIP_PAGE_PREFIXES = ("contact-sheet", "view-", "motion-", "filmstrip-")


def _filmstrip_pages(root: Path, document: Mapping[str, Any] | None) -> list[str]:
    """Readable pages of a verified filmstrip bundle, primary first."""
    entrypoints = document.get("entrypoints") if isinstance(document, Mapping) else None
    primary = entrypoints.get("png") if isinstance(entrypoints, Mapping) else None
    names = sorted(
        (path.name for path in root.glob("*.png") if path.name.startswith(_FILMSTRIP_PAGE_PREFIXES)),
        key=lambda name: (next(i for i, prefix in enumerate(_FILMSTRIP_PAGE_PREFIXES) if name.startswith(prefix)), name),
    )
    ordered: list[str] = []
    if isinstance(primary, str) and "/" not in primary and (root / primary).is_file():
        ordered.append(primary)
    ordered.extend(name for name in names if name not in ordered)
    return [str(root / name) for name in ordered]


def _filmstrip_sidecars(root: Path) -> dict[str, Any]:
    """Executor timing and text findings carried inside the bundle (small JSON/text files)."""
    found: dict[str, Any] = {}
    timing = root / "timing.json"
    if timing.is_file() and timing.stat().st_size < 65536:
        try:
            value = json.loads(timing.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            value = None
        if isinstance(value, Mapping):
            found["timing"] = dict(value)
    else:
        # Bundles from hosts that predate timing.json still say how many frames they hold.
        index = root / "frame-index.json"
        try:
            cards = json.loads(index.read_text(encoding="utf-8")).get("cards") if index.is_file() else None
        except (OSError, UnicodeError, json.JSONDecodeError, AttributeError):
            cards = None
        if isinstance(cards, list):
            found["timing"] = {"frames": len(cards)}
    window = root / "window.json"
    if window.is_file() and window.stat().st_size < 65536:
        try:
            value = json.loads(window.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            value = None
        if isinstance(value, Mapping):
            found["window"] = dict(value)
    previews = sorted(root.glob("motion-*.gif"))
    if previews:
        found["preview"] = str(previews[0])
    findings = root / "findings.txt"
    if findings.is_file() and findings.stat().st_size < 262144:
        try:
            found["findings"] = [line for line in findings.read_text(encoding="utf-8").splitlines() if line.strip()]
        except (OSError, UnicodeError):
            pass
    return found


def _materialize_filmstrip_outputs(
    raw_result: dict[str, Any],
    client: Any,
    *,
    project: str | None = None,
    cache_root: Path | str | None = None,
) -> str:
    """Rehydrate verified published evidence into a durable project cache."""
    import io
    import tempfile
    import zipfile
    from pathlib import PurePosixPath

    artifacts = raw_result.get("outputs", {}).get("artifacts", [])
    bundles = [a for a in artifacts if a.get("name") == "filmstrip_bundle"]
    if len(bundles) != 1:
        raise CapabilityInvocationError("filmstrip task did not publish its evidence bundle")
    artifact = bundles[0]
    digest = str(artifact.get("digest", "")).removeprefix("sha256:")
    if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
        raise CapabilityInvocationError("filmstrip bundle has an invalid digest")
    data = client.media.read_bytes("sha256:" + digest)
    if hashlib.sha256(data).hexdigest() != digest or len(data) != artifact.get("size"):
        raise CapabilityInvocationError("filmstrip bundle does not match its published digest and size")
    parent = _filmstrip_cache_parent(project=project, cache_root=cache_root)
    parent.mkdir(parents=True, exist_ok=True)
    root = parent / digest
    staging = Path(tempfile.mkdtemp(prefix=f".{digest[:12]}-", dir=parent))
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = archive.infolist()
            if len(members) > 10000 or sum(m.file_size for m in members) > 1024 ** 3:
                raise CapabilityInvocationError("filmstrip bundle exceeds evidence extraction limits")
            names: set[str] = set()
            for member in members:
                path = PurePosixPath(member.filename)
                if (path.is_absolute() or not path.parts or ".." in path.parts
                        or "\\" in member.filename or member.filename in names
                        or (member.external_attr >> 16) & 0o170000 == 0o120000):
                    raise CapabilityInvocationError("filmstrip bundle contains an unsafe or duplicate path")
                names.add(member.filename)
                destination = staging.joinpath(*path.parts)
                if member.is_dir():
                    destination.mkdir(parents=True, exist_ok=True)
                else:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_bytes(archive.read(member))
        manifest = staging / "manifest.json"
        document = json.loads(manifest.read_text(encoding="utf-8"))
        if document.get("kind") != "timeline_filmstrip" or not (staging / "frame-index.json").is_file():
            raise CapabilityInvocationError("filmstrip bundle is missing its manifest or frame-index entrypoint")
        declared = document.get("outputs")
        if not isinstance(declared, list):
            raise CapabilityInvocationError("filmstrip manifest lacks member integrity records")
        verified_members: set[str] = set()
        for member in declared:
            if not isinstance(member, Mapping):
                raise CapabilityInvocationError("filmstrip manifest has an invalid member")
            relative = member.get("path")
            if not isinstance(relative, str) or relative in verified_members:
                raise CapabilityInvocationError("filmstrip manifest has a duplicate or invalid path")
            member_path = PurePosixPath(relative)
            if member_path.is_absolute() or ".." in member_path.parts or "\\" in relative:
                raise CapabilityInvocationError("filmstrip manifest member escapes its bundle")
            path = staging.joinpath(*member_path.parts)
            if not path.is_file():
                raise CapabilityInvocationError("filmstrip manifest references a missing member")
            with path.open("rb") as stream:
                member_digest = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
            if member_digest != member.get("content_hash") or path.stat().st_size != member.get("bytes"):
                raise CapabilityInvocationError("filmstrip bundle member integrity mismatch")
            verified_members.add(relative)
        actual_members = {p.relative_to(staging).as_posix() for p in staging.rglob("*") if p.is_file()}
        if actual_members != verified_members | {"manifest.json"}:
            raise CapabilityInvocationError("filmstrip bundle has unrecorded members")
        index_path = staging / "frame-index.json"
        try:
            frame_index = json.loads(index_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise CapabilityInvocationError("filmstrip frame index is invalid") from exc

        def verified_relative_member(value: object, label: str) -> Path | None:
            if value is None:
                return None
            if not isinstance(value, str):
                raise CapabilityInvocationError(f"filmstrip {label} path is invalid")
            relative = PurePosixPath(value)
            if relative.is_absolute() or not relative.parts or ".." in relative.parts or "\\" in value:
                raise CapabilityInvocationError(f"filmstrip {label} path is unsafe")
            candidate = staging.joinpath(*relative.parts)
            if not candidate.is_file() or value not in verified_members:
                raise CapabilityInvocationError(f"filmstrip {label} path is not verified")
            return candidate

        media = frame_index.get("media") if isinstance(frame_index, Mapping) else None
        audio_sidecar = frame_index.get("audio_sidecar") if isinstance(frame_index, Mapping) else None
        media_path = verified_relative_member(media.get("path") if isinstance(media, Mapping) else None, "media")
        audio_path = verified_relative_member(audio_sidecar.get("path") if isinstance(audio_sidecar, Mapping) else None, "audio sidecar")
        media_relative = media_path.relative_to(staging) if media_path is not None else None
        audio_relative = audio_path.relative_to(staging) if audio_path is not None else None
        # Publish only after the archive and every declared member have been
        # verified. A successful retry replaces the prior cache atomically;
        # a failed retry leaves an existing usable cache untouched.
        if root.exists():
            import shutil
            shutil.rmtree(root)
        os.replace(staging, root)
        staging = root
        manifest = root / "manifest.json"
        pages = _filmstrip_pages(root, document)
        static_outputs = {
            "pack_root": str(root),
            "manifest_path": str(manifest),
            "pages": pages,
            "primary_page": pages[0] if pages else None,
            "frame_index": str(root / "frame-index.json"),
        }
        markdown = root / "filmstrip.md"
        if markdown.is_file():
            static_outputs["markdown"] = str(markdown)
        static_outputs.update(_filmstrip_sidecars(root))
        raw_result["outputs"].update(static_outputs)
        if media_relative is not None:
            raw_result["outputs"]["media"] = str(root / media_relative)
        if audio_relative is not None:
            raw_result["outputs"]["audio_analysis"] = str(root / audio_relative)
        return str(manifest)
    except Exception:
        import shutil
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _invocation_outputs(
    raw_result: Mapping[str, Any],
    *,
    manifest_path: str | None,
    capability_id: str | None = None,
) -> dict[str, Any]:
    outputs: dict[str, Any] = {}
    declared = raw_result.get("outputs")
    if isinstance(declared, Mapping):
        outputs.update(declared)
    payload = raw_result.get("payload")
    if isinstance(payload, Mapping) and isinstance(payload.get("outputs"), Mapping):
        outputs.update(payload["outputs"])
    managed_outputs = raw_result.get("managed_outputs")
    if isinstance(managed_outputs, list):
        # These rows are Runtime-owned identities and remain valid after the
        # private attempt spool is removed. Do not substitute their filenames
        # with local paths; callers can request explicit materialization.
        outputs["managed_outputs"] = [
            _json_safe(item) for item in managed_outputs
            if isinstance(item, Mapping)
        ]
    reference_links = raw_result.get("reference_links")
    if isinstance(reference_links, list):
        outputs["reference_links"] = [_json_safe(item) for item in reference_links]
    if manifest_path is not None:
        manifest = Path(manifest_path)
        try:
            document = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            document = None
        is_timeline_manifest = isinstance(document, dict) and document.get("kind") in {
            "timeline_visualize",
            "timeline_visualize_project",
        }
        if capability_id == "rendering.timeline_visualize" or is_timeline_manifest:
            pack_root = manifest.parent
            # Kernel completion publishes every evidence-pack member as its
            # own managed CAS object and removes private staging.  The parent
            # of the durable manifest is therefore a hash fan-out directory,
            # not the logical pack root.  Reuse the frozen loader's verified
            # task-output rehydration so the long-standing ``pack_root`` SDK
            # convenience remains an actually navigable directory.
            # The manifest is the runtime-owned result handle. Rehydration,
            # when needed for navigation, is persisted in the deterministic,
            # project-namespaced Astrid cache.
            outputs["pack_root"] = str(pack_root)
            outputs["manifest_path"] = str(manifest)
            if isinstance(document, dict) and document.get("kind") == "timeline_filmstrip":
                from astrid.packs.rendering.actions.timeline_visualize.inspection_contract import (
                    action_argv,
                )
                outputs["inspection"] = action_argv(
                    "python3", "-m", "astrid", "timelines", "inspect", "--manifest", str(manifest), "--section", "summary"
                )
            is_filmstrip = isinstance(document, dict) and document.get("kind") == "timeline_filmstrip"
            if is_filmstrip:
                outputs["pages"] = _filmstrip_pages(pack_root, document)
                outputs["primary_page"] = outputs["pages"][0] if outputs["pages"] else None
                for key, value in _filmstrip_sidecars(pack_root).items():
                    outputs.setdefault(key, value)
            else:
                outputs["pages"] = [
                    str(path)
                    for path in sorted(pack_root.rglob("PG*.png"))
                    if "filmstrip" not in path.relative_to(pack_root).parts
                ]
            if is_filmstrip:
                markdown = pack_root / "filmstrip.md"
                if markdown.is_file():
                    outputs["markdown"] = str(markdown)
            outputs["file_hashes"] = {
                path.relative_to(pack_root).as_posix(): hashlib.sha256(
                    path.read_bytes()
                ).hexdigest()
                for path in sorted(pack_root.rglob("*"))
                if path.is_file()
            }
    return _json_safe_mapping(outputs)


def _runtime_selected_project(client: Any | None = None) -> str | None:
    """Read the connected runtime's durable selection; never infer locally."""
    if client is None:
        return None
    current = getattr(getattr(client, "projects", None), "current", None)
    if not callable(current):
        raise CapabilityInvocationError("runtime client does not expose current project selection")
    result = current()
    if not result.ok:
        error = result.error
        if getattr(error, "code", None) == "not_found":
            return None
        from .exceptions import _SERVICE_ERROR_CLASSES, ServiceError
        error_type = _SERVICE_ERROR_CLASSES.get(error.code, ServiceError)
        raise error_type(error.message, details=error.details)
    data = result.data
    row = data.get("project") if isinstance(data, Mapping) else None
    if not isinstance(row, Mapping):
        raise CapabilityInvocationError("runtime current project returned an invalid selection")
    ref = row.get("project_id") or row.get("id") or row.get("slug")
    if not isinstance(ref, str) or not ref.strip():
        raise CapabilityInvocationError("runtime current project returned no project identity")
    return ref


def _project_scope(capability: Any) -> str:
    """Return validated executor project scope, defaulting old manifests to required."""
    definition = getattr(capability, "definition", None)
    metadata = definition.get("metadata", {}) if isinstance(definition, Mapping) else {}
    scope = metadata.get("project_scope", "required") if isinstance(metadata, Mapping) else "required"
    if scope not in {"required", "optional"}:
        raise CapabilityInvocationError(
            f"executor {getattr(capability, 'id', '<unknown>')!r} has invalid project_scope {scope!r}"
        )
    return str(scope)


def _validate_generate_script_provenance(
    request_inputs: Mapping[str, Any],
    generation_intent: Mapping[str, Any] | None,
) -> None:
    """A script run publishes only under the provenance of the exact script it was admitted with."""
    if not isinstance(generation_intent, Mapping):
        raise CapabilityValidationError(
            "generation.generate_script requires generation_intent with script provenance")
    expected_sha = request_inputs.get("script_sha256")
    script_source = request_inputs.get("script_source")
    if (
        not isinstance(expected_sha, str) or not expected_sha
        or not isinstance(script_source, str)
        or hashlib.sha256(script_source.encode("utf-8")).hexdigest() != expected_sha
    ):
        raise CapabilityValidationError(
            "generation.generate_script script_source must hash to script_sha256")
    metadata = generation_intent.get("metadata")
    provenance = metadata.get("provenance") if isinstance(metadata, Mapping) else None
    if provenance != {"source": "ad_hoc_script", "script_sha256": expected_sha}:
        raise CapabilityValidationError(
            "generation.generate_script provenance must match admitted script_sha256")


def _validate_generation_intent(
    value: Any,
    *,
    modality: str,
) -> dict[str, Any]:
    """Validate and copy the opaque generation intent envelope."""
    if not isinstance(value, Mapping):
        raise CapabilityValidationError("generation_intent must be an object")
    required_keys = {"version", "modality", "partial_success_policy", "groups"}
    allowed_keys = required_keys | {"metadata"}
    if not required_keys.issubset(value) or set(value) - allowed_keys:
        raise CapabilityValidationError(
            "generation_intent must contain version, modality, "
            "partial_success_policy, groups, and optional metadata"
        )
    version = value["version"]
    if isinstance(version, bool) or not isinstance(version, int) or version != 1:
        raise CapabilityValidationError("generation_intent.version must be 1")
    if value["modality"] != modality:
        raise CapabilityValidationError(
            f"generation_intent.modality must match generation modality {modality!r}"
        )
    partial_success_policy = value["partial_success_policy"]
    if not isinstance(partial_success_policy, str) or partial_success_policy not in {
        "reject", "allow"
    }:
        raise CapabilityValidationError(
            "generation_intent.partial_success_policy must be 'reject' or 'allow'"
        )
    groups = value["groups"]
    if not isinstance(groups, list):
        raise CapabilityValidationError("generation_intent.groups must be a list")
    if not groups:
        raise CapabilityValidationError(
            "generation_intent.groups must contain at least one group"
        )

    copied_groups: list[dict[str, Any]] = []
    seen_group_keys: set[str] = set()
    for group_index, group in enumerate(groups):
        if not isinstance(group, Mapping) or set(group) != {"group_key", "selectors"}:
            raise CapabilityValidationError(
                f"generation_intent.groups[{group_index}] must contain exactly "
                "group_key and selectors"
            )
        group_key = group["group_key"]
        if not isinstance(group_key, str) or not group_key.strip():
            raise CapabilityValidationError(
                f"generation_intent.groups[{group_index}].group_key must be non-empty"
            )
        if group_key in seen_group_keys:
            raise CapabilityValidationError(
                f"generation_intent has duplicate group_key {group_key!r}"
            )
        seen_group_keys.add(group_key)

        selectors = group["selectors"]
        if not isinstance(selectors, list):
            raise CapabilityValidationError(
                f"generation_intent.groups[{group_index}].selectors must be a list"
            )
        if not selectors:
            raise CapabilityValidationError(
                f"generation_intent.groups[{group_index}].selectors must contain "
                "at least one selector"
            )
        copied_selectors: list[dict[str, Any]] = []
        seen_ordinals: set[int] = set()
        seen_variant_keys: set[str] = set()
        for selector_index, selector in enumerate(selectors):
            if not isinstance(selector, Mapping) or not {
                "selector", "ordinal", "variant_key"
            }.issubset(selector) or set(selector) - {
                "selector", "ordinal", "variant_key", "required"
            }:
                raise CapabilityValidationError(
                    f"generation_intent.groups[{group_index}].selectors[{selector_index}] "
                    "must contain selector, ordinal, variant_key, and optional required"
                )
            selector_name = selector["selector"]
            ordinal = selector["ordinal"]
            variant_key = selector["variant_key"]
            if not isinstance(selector_name, str) or not selector_name.strip():
                raise CapabilityValidationError(
                    f"generation_intent.groups[{group_index}].selectors[{selector_index}] "
                    "selector must be non-empty"
                )
            if isinstance(ordinal, bool) or not isinstance(ordinal, int) or ordinal < 0:
                raise CapabilityValidationError(
                    f"generation_intent.groups[{group_index}].selectors[{selector_index}] "
                    "ordinal must be a non-negative integer"
                )
            if not isinstance(variant_key, str) or not variant_key.strip():
                raise CapabilityValidationError(
                    f"generation_intent.groups[{group_index}].selectors[{selector_index}] "
                    "variant_key must be non-empty"
                )
            required = selector.get("required", False)
            if not isinstance(required, bool):
                raise CapabilityValidationError(
                    f"generation_intent.groups[{group_index}].selectors[{selector_index}] "
                    "required must be a boolean"
                )
            if ordinal in seen_ordinals:
                raise CapabilityValidationError(
                    f"generation_intent group {group_key!r} has duplicate ordinal {ordinal}"
                )
            if variant_key in seen_variant_keys:
                raise CapabilityValidationError(
                    f"generation_intent group {group_key!r} has duplicate variant_key "
                    f"{variant_key!r}"
                )
            seen_ordinals.add(ordinal)
            seen_variant_keys.add(variant_key)
            copied_selector = {
                "selector": selector_name,
                "ordinal": ordinal,
                "variant_key": variant_key,
            }
            if "required" in selector:
                copied_selector["required"] = required
            copied_selectors.append(copied_selector)
        copied_groups.append({"group_key": group_key, "selectors": copied_selectors})

    result = {
        "version": 1,
        "modality": modality,
        "partial_success_policy": partial_success_policy,
        "groups": copied_groups,
    }
    if "metadata" in value:
        result["metadata"] = _validate_generation_metadata(value["metadata"])
    return result


# Builtin generation capability ids and their modality; the one table the
# generation preflight and the modality resolver both read.
_GENERATION_MODALITY_BY_CAPABILITY = {
    "generation.generate_image": "image",
    "generation.generate_image_codex": "image",
    "generation.generate_image_openai": "image",
    "generation.generate_video": "video",
    "generation.generate_audio": "audio",
}


def _generation_capability_modality(capability: Any) -> str | None:
    """Resolve a generation modality, including metadata opt-in capabilities."""
    capability_id = str(getattr(capability, "id", capability))
    if capability_id in _GENERATION_MODALITY_BY_CAPABILITY:
        return _GENERATION_MODALITY_BY_CAPABILITY[capability_id]
    if capability_id.startswith("generation.generate_image"):
        return "image"
    if capability_id.startswith("generation.generate_video"):
        return "video"
    if capability_id.startswith("generation.generate_audio"):
        return "audio"
    definition = getattr(capability, "definition", None)
    metadata = definition.get("metadata", {}) if isinstance(definition, Mapping) else {}
    publication = metadata.get("generation_publication") if isinstance(metadata, Mapping) else None
    modality = publication.get("modality") if isinstance(publication, Mapping) else None
    if modality in {"image", "video", "audio"}:
        return str(modality)
    return None


def _generation_primary_output_port(capability: Any, modality: str) -> str:
    """Resolve the single published file port for a typed generation route."""
    expected = {
        "image": "generated_images",
        "video": "generated_videos",
        "audio": "generated_audio",
    }[modality]
    declared_outputs = getattr(capability, "outputs", None)
    if not declared_outputs:
        definition = getattr(capability, "definition", None)
        declared_outputs = (
            definition.get("outputs", ())
            if isinstance(definition, Mapping)
            else getattr(definition, "outputs", ())
        )

    def output_field(output: Any, field: str) -> Any:
        if isinstance(output, Mapping):
            return output.get(field)
        return getattr(output, field, None)

    definition = getattr(capability, "definition", None)
    metadata = definition.get("metadata", {}) if isinstance(definition, Mapping) else getattr(definition, "metadata", {})
    publication = metadata.get("generation_publication") if isinstance(metadata, Mapping) else None
    if isinstance(publication, Mapping) and "output_port" in publication:
        port = publication["output_port"]
        selected = [output for output in declared_outputs or () if output_field(output, "name") == port]
        if (type(publication.get("version")) is not int or publication["version"] != 1
                or publication.get("modality") != modality
                or not isinstance(port, str) or not port.strip() or port != port.strip()
                or len(selected) != 1 or output_field(selected[0], "type") != "file"
                or port == "manifest" or port.endswith("_manifest")
                or output_field(selected[0], "artifact_type") == "metadata/result-manifest"):
            raise CapabilityValidationError("generation publication has an invalid explicit output declaration")
        return port
    if publication is not None and not isinstance(publication, Mapping):
        raise CapabilityValidationError("generation publication metadata must be a mapping")

    candidates = [
        str(output_field(output, "name"))
        for output in declared_outputs or ()
        if output_field(output, "type") == "file"
        and not str(output_field(output, "name") or "").endswith("_manifest")
        and output_field(output, "artifact_type")
    ]
    if candidates.count(expected) == 1:
        return expected
    if len(candidates) == 1:
        return candidates[0]
    untyped_candidates = [
        str(output_field(output, "name"))
        for output in declared_outputs or ()
        if output_field(output, "type") == "file"
        and not str(output_field(output, "name") or "").endswith("_manifest")
    ]
    if len(untyped_candidates) == 1:
        return untyped_candidates[0]
    raise CapabilityValidationError(
        f"generation capability must declare exactly one primary {modality!r} output"
    )


def _automatic_generation_intent(
    capability: Any,
    inputs: Mapping[str, Any],
    *,
    modality: str | None,
) -> dict[str, Any] | None:
    """Build a bounded default publication declaration for typed routes.

    Routes whose output cardinality comes from an opaque prompt file are left
    opt-in: admission cannot safely invent their selector set. Typed routes
    with a declared count, or a single fixed output, can use the canonical
    settlement path without requiring every caller to hand-compose the JSON.
    """
    if modality is None or getattr(capability, "capability_type", None) != "executor":
        return None
    if (str(getattr(capability, "id", "")) == "generation.generate_image_openai"
            and not isinstance(inputs.get("jobs"), str)):
        # OpenAI prompt files must already have expanded from authenticated
        # bytes. A manifest count default is not an output cardinality witness.
        return None
    count_value: Any = inputs.get("count")
    if count_value is None:
        for port in getattr(capability, "inputs", ()) or ():
            if getattr(port, "name", None) == "count":
                count_value = getattr(port, "default", None)
                break
    if count_value is None:
        count = 1
    else:
        try:
            count = int(count_value)
        except (TypeError, ValueError):
            return None
        if count < 1 or count > 128:
            return None
    selectors = []
    for ordinal in range(count):
        selectors.append({
            "selector": f"main-{ordinal}",
            "ordinal": ordinal,
            "variant_key": "original" if ordinal == 0 else f"variant-{ordinal}",
            "required": True,
        })
    return {
        "version": 1,
        "modality": modality,
        "partial_success_policy": "reject",
        "groups": [{"group_key": "main", "selectors": selectors}],
    }


def _generation_publish_effect(
    capability: Any,
    *,
    project: str | None,
    generation_intent: Mapping[str, Any],
    variant_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Compose the sole typed publication effect from validated GEN intent.

    ``variant_context`` is resolved from Runtime before admission.  Keeping
    this branch here means every generation capability shares the same
    publication contract instead of teaching individual executors about
    generation lineage.
    """
    if not isinstance(project, str) or not project.strip():
        raise CapabilityValidationError(
            "generation publication requires a project-scoped task"
        )
    modality = generation_intent["modality"]
    output_port = _generation_primary_output_port(capability, modality)
    groups = []
    for group in generation_intent["groups"]:
        groups.append({
            "group_key": group["group_key"],
            "selectors": [
                {
                    "selector": selector["selector"],
                    "ordinal": selector["ordinal"],
                    "variant_key": selector["variant_key"],
                    "output_port": output_port,
                    **({"required": selector["required"]} if "required" in selector else {}),
                }
                for selector in group["selectors"]
            ],
        })
    payload = {
            "version": 1,
            "modality": modality,
            "generation_type": str(capability.id),
            "metadata": _validate_generation_metadata(generation_intent.get("metadata")),
            "partial_success_policy": generation_intent["partial_success_policy"],
            "groups": groups,
        }
    if variant_context is None:
        return {
            "effect_type": "generation.publish_v1",
            "target_id": project,
            "payload": payload,
        }

    selectors = [selector for group in groups for selector in group["selectors"]]
    if len(selectors) != 1:
        raise CapabilityValidationError(
            "variant generation requests must produce exactly one output"
        )
    selector = selectors[0]
    return {
        "effect_type": "generation.variant.append",
        "target_id": variant_context["generation_id"],
        "expected_version": variant_context["expected_version"],
        "payload": {
            "source_variant_id": variant_context["source_variant_id"],
            "source_object_id": variant_context["source_object_id"],
            "variant_type": "edit",
            "output_name": selector["output_port"],
            "output_ordinal": selector["ordinal"],
            "primary_policy": variant_context["primary_policy"],
        },
    }


def _domain_result_data(result: Any, *, operation: str) -> Any:
    """Unwrap a Runtime DomainResult at the generation admission boundary."""
    if isinstance(result, Mapping):
        ok = result.get("ok")
        data = result.get("data")
        error = result.get("error")
    else:
        ok = getattr(result, "ok", None)
        data = getattr(result, "data", None)
        error = getattr(result, "error", None)
    if ok is not True:
        message = getattr(error, "message", None)
        if message is None and isinstance(error, Mapping):
            message = error.get("message")
        raise CapabilityPreconditionError(
            f"{operation} failed: {message or 'Runtime returned no data'}"
        )
    return data


def _resolve_generation_variant(
    client: Any | None,
    *,
    project: str | None,
    variant_of: Any,
    primary: str,
) -> dict[str, Any]:
    """Resolve and authorize a Runtime generation variant for publication."""
    if not isinstance(variant_of, Mapping):
        raise CapabilityValidationError(
            "variant_of must be an object with generation_id and variant_id"
        )
    generation_id = variant_of.get("generation_id")
    variant_id = variant_of.get("variant_id")
    if not isinstance(generation_id, str) or not generation_id.strip():
        raise CapabilityValidationError("variant_of.generation_id must be a non-empty string")
    if not isinstance(variant_id, str) or not variant_id.strip():
        raise CapabilityValidationError("variant_of.variant_id must be a non-empty string")
    if primary not in {"preserve", "promote"}:
        raise CapabilityValidationError("primary must be 'preserve' or 'promote'")
    if client is None:
        raise CapabilityPreconditionError(
            "variant generation requests require a connected Runtime client"
        )
    generations = getattr(client, "generations", None)
    show = getattr(generations, "show", None)
    variants = getattr(generations, "variants", None)
    if not callable(show) or not callable(variants):
        raise CapabilityPreconditionError(
            "connected Runtime client does not expose generation variant reads"
        )
    generation = _domain_result_data(
        show(project, generation_id), operation="generation lookup"
    )
    if not isinstance(generation, Mapping):
        raise CapabilityPreconditionError("generation lookup returned an invalid resource")
    owner = generation.get("project_id")
    if not isinstance(owner, str) or not owner:
        raise CapabilityPreconditionError("generation lookup returned no project owner")
    owner_matches = owner == project
    if not owner_matches:
        projects = getattr(client, "projects", None)
        project_show = getattr(projects, "show", None)
        if callable(project_show):
            project_row = _domain_result_data(
                project_show(project), operation="project lookup"
            )
            if isinstance(project_row, Mapping):
                owner_matches = owner in {
                    project_row.get("project_id"),
                    project_row.get("id"),
                    project_row.get("slug"),
                }
    if not owner_matches:
        raise CapabilityPreconditionError(
            "variant generation source belongs to a different project"
        )
    version = generation.get("version")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise CapabilityPreconditionError(
            "generation lookup returned no valid current version"
        )
    page = _domain_result_data(
        variants(project, generation_id), operation="generation variant lookup"
    )
    rows = page[0] if isinstance(page, (list, tuple)) and len(page) == 2 else page
    if not isinstance(rows, (list, tuple)):
        raise CapabilityPreconditionError("generation variant lookup returned an invalid page")
    source = next(
        (row for row in rows if isinstance(row, Mapping) and row.get("variant_id") == variant_id),
        None,
    )
    if source is None:
        raise CapabilityPreconditionError(
            f"generation variant {variant_id!r} was not found"
        )
    if source.get("generation_id") not in (None, generation_id):
        raise CapabilityPreconditionError("generation variant belongs to a different generation")
    source_object_id = source.get("object_id")
    if not isinstance(source_object_id, str) or not re.fullmatch(
        r"sha256:[0-9a-f]{64}", source_object_id
    ):
        raise CapabilityPreconditionError(
            "variant_of must reference a generation variant with a managed object"
        )
    return {
        "generation_id": generation_id,
        "expected_version": version,
        "source_variant_id": variant_id,
        "source_object_id": source_object_id,
        "primary_policy": primary,
    }


def _validate_variant_controls(
    variant_of: Any,
    primary: Any,
    *,
    modality: str | None,
    primary_supplied: bool = False,
) -> None:
    """Validate shared publication controls before model preflight."""
    if modality is None:
        if variant_of is None and not primary_supplied:
            return
        raise CapabilityValidationError(
            "variant_of and primary are only accepted for generation capabilities"
        )
    if variant_of is None and primary == "preserve":
        return
    if not isinstance(primary, str) or primary not in {"preserve", "promote"}:
        raise CapabilityValidationError("primary must be 'preserve' or 'promote'")
    if variant_of is None and primary == "promote":
        raise CapabilityValidationError("primary='promote' requires variant_of")


_AUTHORITY_SNAPSHOT_KEYS = frozenset({"filmstrip_snapshot", "input_snapshot", "capture_snapshot"})
_AUTHORITY_FILENAME = "filmstrip-authority.json"


def _import_json_object(importer: Any, project: str, data: bytes, filename: str) -> dict[str, Any]:
    digest = "sha256:" + hashlib.sha256(data).hexdigest()
    result = importer(
        project=project, data=data, filename=filename, media_type="application/json",
        idempotency_key="visualize-object-" + digest[7:39],
    )
    stored = getattr(result, "data", None) if getattr(result, "ok", False) else None
    if not isinstance(stored, Mapping):
        error = getattr(result, "error", None)
        raise CapabilityInvocationError(
            f"could not store {filename} for timeline visualization as a managed object: "
            f"{getattr(error, 'message', None) or error or 'no result'}"
        )
    if (stored.get("digest") or stored.get("object_id")) != digest:
        raise CapabilityInvocationError(f"stored {filename} does not match its digest")
    return {"digest": digest, "filename": filename, "media_type": "application/json", "size_bytes": len(data)}


def _store_visualize_objects(
    client: Any, project: str | None, authority_json: str, snapshot: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Store a visualize task's large host-owned documents as managed objects.

    Returns file-input descriptors: ``filmstrip_authority`` (the whole
    authority the executor reads), and, when the snapshot has them,
    ``timeline`` and ``assets_registry`` (the files the host used to derive
    from the inlined snapshot, with the same bytes). ``None`` means the
    client cannot import bytes and the caller keeps the inline form.
    """
    importer = getattr(getattr(client, "media", None), "import_bytes", None)
    if not callable(importer) or not project:
        return None
    stored = {"filmstrip_authority": _import_json_object(importer, str(project), authority_json.encode("utf-8"), _AUTHORITY_FILENAME)}
    for key, port, filename in (("config", "timeline", "visualize-timeline.json"),
                                ("registry", "assets_registry", "visualize-assets.json")):
        value = snapshot.get(key) if isinstance(snapshot, Mapping) else None
        if isinstance(value, Mapping):
            stored[port] = _import_json_object(importer, str(project), json.dumps(value, sort_keys=True).encode("utf-8"), filename)
    return stored


def _ingested_object_digest(response: Any) -> str | None:
    """The digest from a Runtime object ingestion, whatever shape the transport returned.

    The workspace transport returns the generated envelope ``{"data": {...}, "receipt": ...}``
    (as every other ingest caller reads it); SDK results carry ``ok``/``data``; a bare
    descriptor is accepted too. Reading only the top level made every snapshot-by-reference
    render fail with "Runtime snapshot object digest differs from prepared snapshot".
    """
    if hasattr(response, "ok") and hasattr(response, "data"):
        if not response.ok:
            raise CapabilityInvocationError("Runtime rejected the timeline snapshot object")
        response = response.data
    if isinstance(response, Mapping) and "digest" not in response and isinstance(response.get("data"), Mapping):
        response = response["data"]
    if isinstance(response, Mapping):
        return response.get("digest") or response.get("object_id")
    return getattr(response, "digest", None)


def _refuse_per_call_lease(policy: Mapping[str, Any], execution_request: Any) -> None:
    """A per-call placement has no lease. Refuse one before the task is admitted.

    The host repeats this check against its admitted machine. Here the policy's
    declared lifecycle is all the SDK has; local, attached and retained
    placements keep their idle controls.
    """
    if not isinstance(policy, Mapping) or policy.get("lifecycle") != "per_call":
        return
    try:
        lifecycle = (normalize_execution_request(execution_request) or {}).get("lifecycle")
    except ExecutionRequestError:
        return  # The invocation's own normalization reports the malformed request.
    from astrid.packs.generation.extensions.points.machine_protocol import lease_requested

    if lease_requested(lifecycle):
        raise CapabilityValidationError(
            "per-call machines refuse the lease, keep-warm and idle options of execution_request.lifecycle")


def _paid_machine_request(policy, inputs, metadata, authority):
    """Reconstruct the exact pre-transfer request, including the managed file witnesses."""
    from astrid.core.execution.machine_run import FILE_INPUTS
    from astrid.core.execution.managed_inputs import managed_file_digest
    from astrid.core.generation.placement import paid_request_sha256

    files = {name: managed_file_digest(inputs[name], name).removeprefix("sha256:")
             for name in FILE_INPUTS.intersection(inputs)}
    execution = {k: v for k, v in inputs.items()
                 if k not in FILE_INPUTS and k != "placement_policy" and v is not None}
    return paid_request_sha256(policy=policy, metadata=metadata, files=files, execution=execution,
                               build_commitment=(authority or {}).get("build_commitment"))


# The quoted dry run is the cheapest record of the request digest, so its hint names the seed
# pin and the input files that change it. (The host names the same dimension at dispatch.)
_QUOTE_REPLAY_HINT = ("hint: ensure all inputs including --input seed=<N> and input file contents "
                      "match the quoted dry-run")


def _paid_machine_key(policy, *, project, inputs, metadata, authority, idempotency_key):
    from astrid.core.generation.placement import PaidCallApproval

    reference = policy.get("approval_ref")
    try:
        approval = PaidCallApproval.read(reference)
        digest = _paid_machine_request(policy, inputs, metadata, authority)
    except (TypeError, ValueError) as exc:
        raise CapabilityValidationError(str(exc)) from exc
    if approval.project_id != project:
        raise CapabilityValidationError("paid execution differs from the approved project")
    if approval.request_sha256 != digest:
        raise CapabilityValidationError(
            f"paid execution differs from the approved build or inputs ({_QUOTE_REPLAY_HINT})")
    key = f"machine-call-{reference}"
    if idempotency_key not in (None, key):
        raise CapabilityValidationError("paid execution requires the approved call's idempotency key")
    return key


def _kernel_invoke(
    capability: Any,
    *,
    kind: Any,
    project: str | None,
    inputs: Mapping[str, Any] | None,
    outputs: Mapping[str, Any] | None,
    out: Path | str | None = None,
    brief: Path | str | None = None,
    python_exec: str | None = None,
    orchestrator_args: tuple[str, ...] = (),
    extra_pack_roots: tuple[str, ...] = (),
    idempotency_context: Mapping[str, Any] | None = None,
    idempotency_key: str | None = None,
    admission_metadata: Mapping[str, Any] | None = None,
    generation_intent: Mapping[str, Any] | None = None,
    variant_context: Mapping[str, Any] | None = None,
    execution_request: Mapping[str, Any] | None = None,
    storage_estimate: Mapping[str, int] | None = None,
    child_delegation: Mapping[str, Any] | None = None,
    registry: Any | None = None,
    _client: Any | None = None,
    _recovery: Any | None = None,
    _recovery_metadata: Mapping[str, Any] | None = None,
    rerun: bool = False,
) -> tuple[str, str, str, Path | None, dict[str, Any], bool, Any]:
    """Admit an invocation through the runtime client and generic host.

    The SDK is a client of the workspace runtime.  It must not compose a
    local application, open SQLite, or execute a capability in-process on the
    normal invocation path. ``registry`` is an explicit dependency-injection
    seam for callers that provide test doubles and is intentionally unused by
    the runtime admission request.
    """
    from .command_timing import stage as timing_stage

    del registry

    try:
        reject_caller_execution_binding(execution_request, None)
        execution_request = normalize_execution_request(execution_request)
    except ExecutionRequestError as exc:
        raise CapabilityValidationError(str(exc)) from exc

    request_inputs = dict(inputs or {})
    # Runtime workers expand the manifest command directly and therefore do
    # not see the public SDK's separate ``project=`` argument.  Mirror the
    # in-process executor runner's derivation for declared project_slug ports
    # so project-scoped executors receive the same explicit input on either
    # path.  Callers can still provide the field, subject to preflight's
    # project identity check.
    input_ports = {
        str(port.name)
        for port in (getattr(capability, "inputs", ()) or ())
        if getattr(port, "name", None)
    }
    if project and "project_slug" in input_ports and "project_slug" not in request_inputs:
        request_inputs["project_slug"] = project

    spec: dict[str, Any] = {
        "capability_id": str(capability.id),
        "kind": str(kind),
        "inputs": _json_safe_mapping(request_inputs),
        "outputs": _json_safe_mapping(dict(outputs or {})),
        "extra_pack_roots": list(extra_pack_roots),
    }
    if getattr(capability, "capability_type", str(kind)) == "orchestrator":
        # These are runner-owned fields, not creative inputs.  Keep them in
        # the admitted spec so a live Runtime worker can reconstruct the same
        # OrchestratorRunRequest that the dry-run command preview validated.
        if out not in (None, ""):
            spec["out"] = str(out)
        if brief not in (None, ""):
            spec["brief"] = str(brief)
        if python_exec not in (None, ""):
            spec["python_exec"] = str(python_exec)
        spec["orchestrator_args"] = [str(value) for value in orchestrator_args]
    try:
        spec = merge_execution_request_inputs(execution_request, spec)
    except ExecutionRequestError as exc:
        raise CapabilityValidationError(str(exc)) from exc
    paid_policy = None

    def pending_call_error(reason):
        if paid_policy is None:
            return None
        from astrid.core.execution.machine_attempts import (
            SubmissionUncertain,
            paid_submission_pending,
        )

        if paid_submission_pending(paid_policy.get("approval_ref")):
            return SubmissionUncertain(reason)
        return None

    def approved_key():
        try:
            key = _paid_machine_key(
                paid_policy, project=project, inputs=spec["inputs"],
                metadata=(generation_intent or {}).get("metadata", {}),
                authority=idempotency_context, idempotency_key=idempotency_key,
            )
            if rerun:
                raise CapabilityValidationError("Cannot rerun a paid call. Check the original task.")
            return key
        except CapabilityValidationError as exc:
            # An expired approval cannot be used even to replay task creation.
            # Preserve the host's outstanding-call warning without dispatch.
            error = pending_call_error(str(exc).rstrip("."))
            if error is not None:
                raise CapabilityValidationError(str(error), details={"code": error.code}) from exc
            raise

    if str(capability.id) == "vibecomfy.run":
        raw_policy = spec["inputs"].get("placement_policy")
        if raw_policy:
            try:
                policy = json.loads(raw_policy)
            except (TypeError, ValueError) as exc:
                raise CapabilityValidationError("invalid generation placement policy") from exc
            if not isinstance(policy, dict):
                raise CapabilityValidationError("invalid generation placement policy")
            _refuse_per_call_lease(policy, execution_request)
            if policy.get("paid") or "approval_ref" in policy:
                paid_policy = policy
                idempotency_key = approved_key()
        # Canonical sibling/source invocations use the same preflight as the
        # direct remote task route.  Convert request-owned descriptors into the
        # preflight view when callers supplied only the frozen request, and do
        # this before any task admission or worker work.
        canonical_names = {"python", "companion", "source", "source_video"}
        contract_inputs = (
            execution_request.get("inputs", [])
            if isinstance(execution_request, Mapping)
            else []
        )
        preflight_inputs = dict(request_inputs)
        if isinstance(contract_inputs, list):
            for item in contract_inputs:
                if not isinstance(item, Mapping) or not isinstance(item.get("name"), str):
                    continue
                preflight_inputs.setdefault(
                    str(item["name"]),
                    {
                        "object_id": item.get("object_id"),
                        "digest": item.get("digest") or item.get("object_id"),
                        "filename": item.get("filename"),
                    },
                )
        if (
            canonical_names & set(preflight_inputs)
            or isinstance(execution_request, Mapping)
            and "workflow" in execution_request
        ):
            from .remote import _vibecomfy_invocation_preflight

            # ``invoke_result`` receives the public AstridClient, whose
            # Runtime object reader lives behind the two SDK composition
            # layers (AstridClient -> RemoteAstridClient -> WorkspaceClient).
            # Unwrap both layers before the canonical bundle preflight.  The
            # old one-layer lookup rejected every real public-client call
            # before admission, even though the reader was available.
            remote = getattr(_client, "_remote", _client)
            transport = getattr(remote, "_transport", remote)
            if not callable(getattr(transport, "get_object", None)):
                raise CapabilityValidationError(
                    "canonical VibeComfy preflight requires the runtime object reader"
                )
            try:
                with timing_stage("SDK admission preflight"):
                    spec["invocation_preflight"] = _vibecomfy_invocation_preflight(
                        transport,
                        {"inputs": preflight_inputs},
                        strict=True,
                    )
            except Exception as exc:  # noqa: BLE001 - admission validation boundary
                from .generation import LOCAL_REFUSAL_SCOPE

                raise CapabilityValidationError(
                    f"VibeComfy invocation preflight failed: {exc}. {LOCAL_REFUSAL_SCOPE}."
                ) from exc
    if str(capability.id) in {"generation.generate_image_codex", "generation.generate_image_openai"}:
        # Bounded host profiles consume typed params as their single input
        # authority, including the ordered CAS descriptors.
        spec["params"] = spec.pop("inputs")
    if idempotency_context:
        authority = dict(idempotency_context)
        if authority.get("authority_object"):
            # The full authority (with its snapshot) is a managed object; the
            # spec keeps the small fields and the object's digest.
            authority = {key: value for key, value in authority.items() if key not in _AUTHORITY_SNAPSHOT_KEYS}
        spec["authority_context"] = _json_safe_mapping(authority)
    if admission_metadata:
        # Keep the transparent estimate out of capability inputs: it is task
        # admission evidence, not an executor-authored input.
        spec["admission_metadata"] = _json_safe_mapping(dict(admission_metadata))
    # Managed renders authorize their snapshot registry media at admission:
    # derive task input_object_ids from the immutable timeline snapshot so
    # the generic host can materialize registry assets below the attempt.
    input_manifest: list[str] = []
    input_digests: list[dict[str, str]] = []
    # File ports are Runtime-owned CAS inputs on the task path.  Keep the
    # digest in both the explicit input-digest witness and the authorization
    # manifest; otherwise a remote GenericPackHost can see the descriptor but
    # is correctly forbidden from fetching it.  This was especially easy to
    # miss for VibeComfy's canonical sibling bundle and managed source video.
    file_input_names = [
        str(port.name)
        for port in (getattr(capability, "inputs", ()) or ())
        if getattr(port, "name", None)
        and str(getattr(port, "type", "")).lower() == "file"
    ]
    ordered_file_names = (file_input_names if str(capability.id) == "generation.generate_image_openai"
                          else sorted(file_input_names))
    for name in ordered_file_names:
        value = spec.get("inputs", request_inputs).get(name)
        if value is None:
            continue
        from astrid.core.execution.managed_inputs import managed_file_digest

        try:
            canonical = managed_file_digest(value, name)
        except ValueError as exc:
            raise CapabilityValidationError(str(exc)) from exc
        if canonical not in input_manifest:
            input_manifest.append(canonical)
        input_digests.append({"name": name, "digest": canonical})
    if input_digests:
        spec["input_digests"] = input_digests
    if variant_context is not None:
        source_object_id = variant_context.get("source_object_id")
        if not isinstance(source_object_id, str) or not re.fullmatch(
            r"sha256:[0-9a-f]{64}", source_object_id
        ):
            raise CapabilityValidationError(
                "variant generation source object must be a managed SHA-256 digest"
            )
        input_manifest.append(source_object_id)
    if str(capability.id) == "generation.generate_image_codex":
        # ``input_manifest`` already contains every declared file port,
        # including these Codex reference roles.  Use a separate set for the
        # role-level distinctness check; consulting ``input_manifest`` here
        # makes the first reference appear to duplicate itself and rejects
        # every valid Codex reference invocation.
        seen_reference_digests: set[str] = set()
        codex_reference_digests: list[str] = []
        for name in ("image_ref", "style_ref", "brand_ref"):
            reference = request_inputs.get(name)
            if reference is None:
                continue
            if not isinstance(reference, Mapping):
                raise CapabilityValidationError(f"{name} requires a managed image descriptor")
            digest = str(reference.get("digest") or reference.get("object_id") or "").removeprefix("sha256:")
            if not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise CapabilityValidationError(f"{name} requires a managed SHA-256 digest")
            canonical_digest = "sha256:" + digest
            if canonical_digest in seen_reference_digests:
                raise CapabilityValidationError("Codex reference roles must use distinct images")
            seen_reference_digests.add(canonical_digest)
            codex_reference_digests.append(canonical_digest)
        extra_refs = request_inputs.get("extra_refs") or []
        if not isinstance(extra_refs, list):
            raise CapabilityValidationError("extra_refs must be an ordered list of managed image descriptors")
        for index, reference in enumerate(extra_refs):
            if not isinstance(reference, Mapping):
                raise CapabilityValidationError(f"extra_refs[{index}] must be a managed image descriptor")
            digest = str(reference.get("digest") or reference.get("object_id") or "").removeprefix("sha256:")
            if not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise CapabilityValidationError(f"extra_refs[{index}] requires a managed SHA-256 digest")
            canonical_digest = "sha256:" + digest
            if canonical_digest in seen_reference_digests:
                raise CapabilityValidationError("Codex reference roles must use distinct images")
            seen_reference_digests.add(canonical_digest)
            codex_reference_digests.append(canonical_digest)
        if codex_reference_digests:
            if len(codex_reference_digests) > 4:
                raise CapabilityValidationError("Codex accepts at most four ordered reference images")
            codex_reference_set = set(codex_reference_digests)
            input_manifest = [
                digest for digest in input_manifest
                if digest not in codex_reference_set
            ] + codex_reference_digests
    raw_snapshot = request_inputs.get("timeline_snapshot")
    if isinstance(raw_snapshot, Mapping):
        raw_registry = raw_snapshot.get("registry")
        raw_assets = raw_registry.get("assets") if isinstance(raw_registry, Mapping) else None
        if isinstance(raw_assets, Mapping):
            seen: set[str] = set()
            for entry in raw_assets.values():
                if not isinstance(entry, Mapping):
                    continue
                candidate = next(
                    (
                        value
                        for value in (
                            entry.get("object_id"),
                            entry.get("media_id"),
                            entry.get("content_sha256"),
                            entry.get("digest"),
                            entry.get("sha256"),
                            entry.get("hash"),
                        )
                        if isinstance(value, str)
                        and len(value.removeprefix("sha256:")) == 64
                        and all(
                            ch in "0123456789abcdef"
                            for ch in value.removeprefix("sha256:")
                        )
                    ),
                    None,
                )
                if candidate is None:
                    continue
                normalized = candidate.removeprefix("sha256:")
                if normalized in seen:
                    continue
                seen.add(normalized)
                input_manifest.append(candidate)

    # Timeline visualization carries its immutable snapshot in the
    # host-owned authority context rather than in public ``inputs``.  The
    # registry media still needs to be part of the admission manifest so the
    # generic host can fetch and hash-check those objects before the child
    # renders source previews.
    if (str(capability.id) == "rendering.timeline_visualize"
            and isinstance(idempotency_context, Mapping)
            and idempotency_context.get("mode") in {"filmstrip", "input_only", "composed_capture", "scene_only"}):
        authority_snapshot = (
            idempotency_context.get("filmstrip_snapshot")
            or idempotency_context.get("input_snapshot")
            or idempotency_context.get("capture_snapshot")
        )
        authority_registry = (
            authority_snapshot.get("registry")
            if isinstance(authority_snapshot, Mapping)
            else None
        )
        authority_assets = (
            authority_registry.get("assets")
            if isinstance(authority_registry, Mapping)
            else None
        )
        if isinstance(authority_assets, Mapping):
            seen = {str(value).removeprefix("sha256:") for value in input_manifest}
            for entry in authority_assets.values():
                if not isinstance(entry, Mapping):
                    continue
                candidate = next(
                    (
                        value
                        for value in (
                            entry.get("object_id"),
                            entry.get("media_id"),
                            entry.get("content_sha256"),
                            entry.get("digest"),
                            entry.get("sha256"),
                            entry.get("hash"),
                        )
                        if isinstance(value, str)
                        and len(value.removeprefix("sha256:")) == 64
                        and all(
                            ch in "0123456789abcdef"
                            for ch in value.removeprefix("sha256:")
                        )
                    ),
                    None,
                )
                if candidate is None:
                    continue
                normalized = candidate.removeprefix("sha256:")
                if normalized in seen:
                    continue
                seen.add(normalized)
                input_manifest.append(candidate)

    if (str(capability.id) == "rendering.timeline_visualize"
            and isinstance(idempotency_context, Mapping)
            and idempotency_context.get("mode") == "filmstrip"):
        # This authority is minted by managed-render preflight, never by a
        # public file argument. Generic-host materialization requires the
        # same immutable object in both inputs and the authorization manifest.
        video_id = idempotency_context.get("video_object_id")
        video_input = request_inputs.get("rendered_video")
        if (not isinstance(video_id, str) or not video_id.startswith("sha256:")
                or len(video_id) != 71
                or any(c not in "0123456789abcdef" for c in video_id[7:])
                or not isinstance(video_input, Mapping)
                or video_input.get("digest") != video_id
                or video_input.get("object_id") != video_id):
            raise CapabilityValidationError("filmstrip video admission identity mismatch")
        input_manifest.append(video_id)

    if (str(capability.id) == "rendering.timeline_visualize"
            and isinstance(idempotency_context, Mapping) and idempotency_context.get("mode") == "revision_diff"):
        compiled = idempotency_context["revision_diff"]
        for side in ("before", "after"):
            for asset in compiled[side]["registry"].get("assets", {}).values():
                if not isinstance(asset, Mapping):
                    continue
                digest = next((asset.get(key) for key in ("object_id", "media_id", "content_sha256", "digest")
                               if isinstance(asset.get(key), str) and re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", asset[key])), None)
                if digest is None:
                    raise CapabilityValidationError("revision diff media lacks immutable managed digest authority")
                normalized = "sha256:" + digest.removeprefix("sha256:")
                if normalized not in input_manifest:
                    input_manifest.append(normalized)
    if str(capability.id) == "rendering.timeline_visualize":
        authority_input = request_inputs.get("filmstrip_authority")
        if isinstance(authority_input, Mapping):
            authority_digest = authority_input.get("digest")
            if not isinstance(authority_digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", authority_digest):
                raise CapabilityValidationError("filmstrip authority object must be a sha256 managed digest")
            input_manifest.append(authority_digest)
        transcript_input = request_inputs.get("transcript.json")
        if transcript_input is not None:
            if (
                not isinstance(transcript_input, Mapping)
                or not isinstance(transcript_input.get("digest"), str)
                or not isinstance(transcript_input.get("object_id"), str)
                or transcript_input["digest"] != transcript_input["object_id"]
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", transcript_input["digest"])
            ):
                raise CapabilityValidationError(
                    "transcript_file admission identity must be a matching sha256 digest/object_id"
                )
            input_manifest.append(transcript_input["digest"])

    # A filmstrip authority snapshot can mention the rendered video both as
    # the explicit ``rendered_video`` input and as a registry entry.  The
    # execution-request contract is an ordered *set* of CAS identities, so
    # collapse repeated witnesses before admission while retaining the first
    # occurrence's order.  Without this, an otherwise valid render->visualize
    # handoff is rejected as ``input_object_ids contains duplicate object IDs``.
    if input_manifest:
        unique_manifest: list[str] = []
        seen_manifest: set[str] = set()
        for object_id in input_manifest:
            normalized_id = str(object_id)
            if normalized_id in seen_manifest:
                continue
            seen_manifest.add(normalized_id)
            unique_manifest.append(normalized_id)
        input_manifest = unique_manifest

    try:
        input_manifest = merge_execution_input_manifest(
            execution_request,
            input_manifest,
        )
    except ExecutionRequestError as exc:
        raise CapabilityValidationError(str(exc)) from exc

    # Admission has already used the projected documents to derive media and
    # storage bounds. Persist each exact projection once in Runtime CAS and
    # send only its digest/revision identity in the task request.
    spec_inputs: dict[str, Any] = spec.get("inputs") if isinstance(spec.get("inputs"), dict) else {}
    snapshot_context: dict[str, Any] = spec.get("authority_context") if isinstance(spec.get("authority_context"), dict) else {}
    has_inline_snapshot = isinstance(spec_inputs.get("timeline_snapshot"), Mapping) or any(
        isinstance(snapshot_context.get(key), Mapping)
        for key in ("filmstrip_snapshot", "input_snapshot", "capture_snapshot")
    )
    # Capture admission must validate the candidate and every duplicate before
    # Runtime publishes anything. Leave its inline snapshot for that publisher.
    capture_snapshot = snapshot_context.get("capture_snapshot")
    capture_authority = capture_snapshot.get("metadata", {}).get("capture_authority", {}) if isinstance(capture_snapshot, Mapping) else {}
    # A working copy whose candidate was not forwarded cannot be certified: it
    # is sent as explicit CAS-only data, never as a revision or working copy.
    candidate_forwarded = isinstance(spec_inputs.get("authoring_preview"), Mapping)

    def uncertified(snapshot: Any) -> bool:
        metadata = snapshot.get("metadata") if isinstance(snapshot, Mapping) else None
        return (isinstance(metadata, Mapping) and isinstance(metadata.get("working_copy"), Mapping)
                and not candidate_forwarded)

    runtime_capture = (str(capability.id) == "rendering.timeline_visualize"
                       and bool(capture_authority.get("parent_revision_id"))
                       and not uncertified(capture_snapshot))
    if str(capability.id) in {"rendering.render", "rendering.timeline_visualize"} and has_inline_snapshot and not runtime_capture:
        remote = getattr(_client, "_remote", _client)
        transport = getattr(remote, "_transport", remote)
        ingest = getattr(transport, "ingest_project_object", None)
        if not callable(ingest):
            raise CapabilityInvocationError("snapshot reference admission requires Runtime object ingestion")

        def publish_snapshot(snapshot: Mapping[str, Any], provenance: Mapping[str, Any]) -> dict[str, Any]:
            encoded = json.dumps(snapshot, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            digest = "sha256:" + hashlib.sha256(encoded).hexdigest()
            response = ingest(project, encoded, media_type="application/json",
                              idempotency_key="timeline-snapshot-" + digest.removeprefix("sha256:"),
                              filename="timeline-snapshot.json")
            returned_digest = _ingested_object_digest(response)
            if returned_digest != digest:
                raise CapabilityInvocationError("Runtime snapshot object digest differs from prepared snapshot")
            if digest not in input_manifest:
                input_manifest.append(digest)
            if uncertified(snapshot):
                return {"digest": digest, "project_id": provenance.get("project_id"),
                        "timeline_id": provenance.get("timeline_id"), "source_kind": "cas"}
            revision_id = provenance.get("revision_id")
            metadata = snapshot.get("metadata") if isinstance(snapshot.get("metadata"), Mapping) else {}
            working_copy = metadata.get("working_copy") if isinstance(metadata.get("working_copy"), Mapping) else None
            binding = None
            if isinstance(working_copy, Mapping) and working_copy.get("candidate_parent_revision_id") == revision_id:
                base = working_copy.get("base_parent")
                if isinstance(base, Mapping):
                    binding = {
                        "candidate_digest": working_copy.get("candidate_digest"),
                        "publication_digest": working_copy.get("publication_digest"),
                        "base_revision_id": base.get("revision_id"),
                        "base_revision_digest": base.get("content_digest"),
                    }
            source_kind = "working_copy" if binding is not None else ("revision" if revision_id else "cas")
            return {
                "digest": digest,
                "project_id": provenance.get("project_id"),
                "timeline_id": provenance.get("timeline_id"),
                "revision_id": revision_id,
                "revision_digest": binding["candidate_digest"] if binding is not None else provenance.get("revision_digest"),
                "source_kind": source_kind,
                **({"working_copy": binding} if binding is not None else {}),
            }

        render_authority = spec_inputs.get("timeline_authority") if isinstance(spec_inputs.get("timeline_authority"), Mapping) else {}
        snapshot = spec_inputs.pop("timeline_snapshot", None)
        if isinstance(snapshot, Mapping):
            spec_inputs["timeline_snapshot_ref"] = publish_snapshot(snapshot, {
                "project_id": render_authority.get("project_id"),
                "timeline_id": render_authority.get("timeline_id"),
                "revision_id": render_authority.get("parent_revision_id"),
                "revision_digest": render_authority.get("parent_content_digest"),
            })
        context = spec.get("authority_context")
        if isinstance(context, dict):
            for key in ("filmstrip_snapshot", "input_snapshot", "capture_snapshot"):
                snapshot = context.pop(key, None)
                if not isinstance(snapshot, Mapping):
                    continue
                metadata = snapshot.get("metadata") if isinstance(snapshot.get("metadata"), Mapping) else {}
                canonical = metadata.get("canonical_timeline") if isinstance(metadata.get("canonical_timeline"), Mapping) else {}
                capture = metadata.get("capture_authority") if isinstance(metadata.get("capture_authority"), Mapping) else {}
                context[key + "_ref"] = publish_snapshot(snapshot, {
                    "project_id": context.get("project_id") or canonical.get("project_id") or capture.get("project_id"),
                    "timeline_id": context.get("timeline_id") or canonical.get("timeline_id") or capture.get("timeline_id"),
                    "revision_id": context.get("revision_id") or canonical.get("parent_revision_id") or capture.get("parent_revision_id"),
                    "revision_digest": canonical.get("parent_content_digest") or capture.get("parent_content_digest"),
                })
            filmstrip = spec_inputs.get("filmstrip_authority")
            if isinstance(filmstrip, str):
                parsed = json.loads(filmstrip)
                if isinstance(parsed, dict):
                    for key in ("filmstrip_snapshot", "input_snapshot", "capture_snapshot"):
                        if key in parsed and key + "_ref" in context:
                            duplicate_digest = "sha256:" + hashlib.sha256(
                                json.dumps(parsed[key], sort_keys=True, separators=(",", ":"),
                                           ensure_ascii=False).encode("utf-8")
                            ).hexdigest()
                            if duplicate_digest != context[key + "_ref"]["digest"]:
                                raise CapabilityValidationError("filmstrip authority snapshot differs from prepared capture")
                            parsed[key + "_ref"] = context[key + "_ref"]
                            del parsed[key]
                    spec_inputs["filmstrip_authority"] = json.dumps(
                        parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                    )

    if _client is None:
        raise CapabilityInvocationError(
            "explicit generated runtime client is required for task admission"
        )

    tasks = getattr(_client, "tasks", None)
    create_task = getattr(tasks, "create", None)
    if not callable(create_task):
        raise CapabilityInvocationError(
            "runtime client does not expose generated task admission"
        )
    admission = {
        "project_id": project,
        "capability": str(capability.id),
        "spec": spec,
        "input_manifest": input_manifest,
        # RemoteTasks allocates one fresh key for this admission. Its frozen
        # arguments retain that key across transport retries and recovery;
        # matching content in a later invocation is a new request.
        "storage_estimate": dict(storage_estimate) if storage_estimate is not None else None,
    }
    if idempotency_key is not None:
        admission["idempotency_key"] = idempotency_key
    if str(capability.id) == "generation.generate_script":
        _validate_generate_script_provenance(request_inputs, generation_intent)
    if generation_intent is not None:
        admission["generation_intent"] = generation_intent
        admission["settlement_effect"] = _generation_publish_effect(
            capability,
            project=project,
            generation_intent=generation_intent,
            variant_context=variant_context,
        )
    if execution_request is not None:
        admission["execution_request"] = dict(execution_request)
    if child_delegation is not None:
        from ._child_bridge import _validate_child_policy

        admission["child_delegation"] = _validate_child_policy(child_delegation)
    def admit(request: Mapping[str, Any], *, replace_frozen: bool = False) -> Any:
        request = dict(request)
        if paid_policy is not None:
            # Runtime object preflight may have outlasted the approval.
            approved_key()
        if _recovery is None:
            return create_task(**request)
        prepare = getattr(tasks, "prepare_admission", None)
        dispatch = getattr(tasks, "dispatch_admission", None)
        if not callable(prepare) or not callable(dispatch):
            raise CapabilityInvocationError("recovery requires separable Runtime task admission")
        if project:
            resolved = tasks._typed("get_project", project)
            if not resolved.ok:
                raise CapabilityInvocationError("recovery cannot resolve the canonical task project")
            canonical_project = (resolved.data.get("project_id") if isinstance(resolved.data, Mapping)
                                 else getattr(resolved.data, "project_id", None))
            if not isinstance(canonical_project, str) or not canonical_project:
                raise CapabilityInvocationError("recovery project lookup returned no canonical identity")
            if paid_policy is not None and canonical_project != project:
                raise CapabilityValidationError("paid execution differs from the approved project")
            request["project_id"] = canonical_project
            if isinstance(request.get("settlement_effect"), Mapping):
                effect = dict(request["settlement_effect"])
                if effect.get("target_id") == project:
                    effect["target_id"] = canonical_project
                request["settlement_effect"] = effect
        prepared = prepare(**request)
        if not prepared.ok:
            return prepared
        if replace_frozen:
            _recovery.freeze(prepared.data, metadata=_recovery_metadata or {}, replace=True)
        else:
            _recovery.freeze(prepared.data, metadata=_recovery_metadata or {})
        return dispatch(prepared.data)

    def unresolved_submission(task):
        if _task_state(task) not in _FAILED_TASK_STATES:
            return None
        result = task.get("result")
        if isinstance(result, Mapping):
            for field in ("error", "host_failure"):
                failure = result.get(field)
                if isinstance(failure, Mapping) and failure.get("code") == "machine_submission_uncertain":
                    return failure
        # A replay can omit the failure payload. Check the outstanding call
        # before offering any advice about another paid invocation.
        pending = pending_call_error("provider call ID not recorded")
        return pending.to_envelope() if pending is not None else None

    submitted_at = datetime.now(timezone.utc)
    with timing_stage("task creation"):
        data, rejection = _admission_resource(admit(admission))
    if rejection is not None:
        return "", "", "", None, {"ok": False, "error": rejection}, False, None
    replay = _admission_replay(data, submitted_at)
    failure = unresolved_submission(data)
    if replay is not None and _task_state(data) in _FAILED_TASK_STATES and rerun and failure is None:
        # The deterministic key returned the earlier failed task. A rerun
        # admits a fresh task under a new key; the failed one stays as history.
        # (With a recovery receipt the new admission replaces the frozen one.)
        replay = None
        admission = {**admission, "deterministic_idempotency": False, "idempotency_key": uuid.uuid4().hex}
        with timing_stage("task creation"):
            data, rejection = _admission_resource(admit(admission, replace_frozen=True))
        if rejection is not None:
            return "", "", "", None, {"ok": False, "error": rejection}, False, None
        failure = unresolved_submission(data)

    run_id = str(data.get("run_id") or "")
    task_id = str(data.get("task_id") or "")
    if not run_id or not task_id:
        raise CapabilityInvocationError(
            "runtime task admission returned an incomplete task resource"
        )
    if _recovery is not None:
        _recovery.locate(data)
    attempt_id = str(data.get("attempt_id") or "")
    raw_result = {
        "ok": True,
        "run_id": run_id,
        "kernel_run_id": run_id,
        "kernel_task_id": task_id,
        "kernel_attempt_id": attempt_id,
        "task": dict(data),
    }
    if replay is not None:
        raw_result["replayed"] = replay
    if failure is not None:
        # A terminal task may already be visible inside the replay clock skew.
        error = {
            "code": failure["code"],
            "message": failure.get("message") or "Machine submission uncertain. Do not resubmit.",
            "details": {"task_id": task_id, "run_id": run_id, "attempt_id": attempt_id},
        }
        return run_id, task_id, attempt_id, None, {**raw_result, "ok": False, "error": error}, False, None
    if replay is not None and _task_state(data) in _FAILED_TASK_STATES:
        # Refuse silently re-serving a failure: say what was replayed and how to run it again.
        error = {
            "code": "replayed_failed_task",
            "message": (
                f"task {task_id} already {_task_state(data)} with this exact input "
                f"(created {replay['created_at']}); it was replayed, not re-run. "
                + ("Confirm the original call is settled. Any later paid call requires a new approval."
                   if paid_policy is not None
                   else "Pass rerun=True (CLI: --rerun) to admit a fresh task.")
            ),
            "details": {"task_id": task_id, "run_id": run_id, "replayed": replay},
        }
        return run_id, task_id, attempt_id, None, {**raw_result, "ok": False, "error": error}, False, None
    return run_id, task_id, attempt_id, None, raw_result, True, None


_FAILED_TASK_STATES = frozenset({"failed", "cancelled"})
# Runtime created_at is the commit time of the admission. A fresh admission is
# stamped after our submit time; allow a little clock skew before calling it old.
_REPLAY_CLOCK_SKEW = timedelta(seconds=2)


def _task_state(data: Mapping[str, Any]) -> str:
    return str(data.get("state") or data.get("status") or "").lower()


def _admission_resource(
    result: Any,
) -> tuple[Mapping[str, Any] | None, dict[str, Any] | None]:
    """Return the admitted task resource or the runtime rejection."""
    result_ok = bool(getattr(result, "ok", isinstance(result, Mapping)))
    data = getattr(result, "data", result if isinstance(result, Mapping) else None)
    if not result_ok:
        error = getattr(result, "error", None)
        if hasattr(error, "as_dict"):
            error = error.as_dict()
        elif isinstance(error, Mapping):
            error = dict(error)
        else:
            error = {
                "code": "runtime_error",
                "message": "runtime rejected task admission",
                "details": {},
            }
        return None, error
    if not isinstance(data, Mapping):
        raise CapabilityInvocationError("runtime task admission returned no task resource")
    return data, None


def _admission_replay(
    data: Mapping[str, Any],
    submitted_at: datetime,
) -> dict[str, Any] | None:
    """Describe the admitted task when the Runtime returned an earlier task (idempotent replay).

    A fresh admission is created at or after ``submitted_at``; a task created
    before the submit (beyond clock skew) can only have come from the replayed key.
    """
    raw_created = data.get("created_at")
    if not isinstance(raw_created, str) or not raw_created:
        return None
    try:
        created = datetime.fromisoformat(raw_created.replace("Z", "+00:00"))
    except ValueError:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    if created >= submitted_at - _REPLAY_CLOCK_SKEW:
        return None
    return {
        "task_id": str(data.get("task_id") or ""),
        "run_id": str(data.get("run_id") or ""),
        "state": _task_state(data),
        "created_at": raw_created,
    }


def _read_task_managed_outputs(
    client: Any,
    task_id: str,
) -> tuple[list[Any] | None, dict[str, Any] | None]:
    """Read the Runtime-owned managed-output page for one completed task."""
    tasks = getattr(client, "tasks", None)
    reader = getattr(tasks, "list_managed_outputs", None)
    if not callable(reader):
        return None, {
            "code": "managed_output_readback_unavailable",
            "message": "runtime client does not expose task managed-output readback",
            "details": {"task_id": task_id},
        }
    try:
        value = reader(task_id)
    except Exception as exc:
        return None, {
            "code": "managed_output_readback_unavailable",
            "message": "managed outputs could not be read for the completed task",
            "details": {"task_id": task_id, "error_type": type(exc).__name__},
        }
    if hasattr(value, "ok") and hasattr(value, "data"):
        if not bool(value.ok):
            error = getattr(value, "error", None)
            if hasattr(error, "as_dict"):
                error = error.as_dict()
            return None, {
                "code": "managed_output_readback_unavailable",
                "message": "managed outputs could not be read for the completed task",
                "details": _json_safe(error) if error is not None else {"task_id": task_id},
            }
        value = value.data
    if isinstance(value, (list, tuple)) and len(value) == 2 and isinstance(value[0], list):
        return list(value[0]), None
    if isinstance(value, list):
        return value, None
    return None, {
        "code": "managed_output_readback_invalid",
        "message": "managed-output readback returned an invalid page",
        "details": {"task_id": task_id},
    }


_MANAGED_OUTPUT_SETTLE_SECONDS = 10.0
_MANAGED_OUTPUT_SETTLE_POLL_SECONDS = 0.5


def _settle_task_managed_outputs(
    client: Any,
    task_id: str,
    *,
    expects_outputs: bool,
    timeout_seconds: float = _MANAGED_OUTPUT_SETTLE_SECONDS,
    poll_seconds: float = _MANAGED_OUTPUT_SETTLE_POLL_SECONDS,
) -> tuple[list[Any] | None, dict[str, Any] | None]:
    """Read a terminal task's managed outputs, polling briefly while they settle.

    A capability that declares outputs must not finish with an empty listing:
    rows may land a moment after the task turns terminal, so poll (bounded) and
    then fail naming the task instead of returning ok with nothing.
    """
    deadline = time.monotonic() + float(timeout_seconds)
    while True:
        rows, read_error = _read_task_managed_outputs(client, task_id)
        if read_error is not None:
            return None, read_error
        if rows or not expects_outputs:
            return rows or [], None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, {
                "code": "managed_outputs_unsettled",
                "message": (
                    f"task {task_id} is terminal but listed no managed outputs after "
                    f"{float(timeout_seconds):g} s; inspect it with "
                    f"python3 -m astrid tasks show {task_id}"
                ),
                "details": {"task_id": task_id, "timeout_seconds": float(timeout_seconds)},
            }
        time.sleep(min(float(poll_seconds), remaining))


def _capability_declares_outputs(capability: Any) -> bool:
    declared = getattr(capability, "outputs", None)
    if not declared:
        definition = getattr(capability, "definition", None)
        declared = (
            definition.get("outputs", ())
            if isinstance(definition, Mapping)
            else getattr(definition, "outputs", ())
        )
    return bool(declared)


_RUNPOD_CLAIM_CAPABILITY_ID = "runpod.claim"


def _generation_placement(
    task: Mapping[str, Any], *, allow_direct_spec: bool = False,
) -> tuple[str, Mapping[str, Any]] | None:
    """Read only the admitted executable. Never rediscover a provider while following a task."""
    spec = task_executable_spec(task)
    if spec is None and allow_direct_spec:
        spec = task.get("spec")
    if not isinstance(spec, Mapping):
        return None
    capability_id = spec.get("capability_id")
    inputs = spec.get("inputs")
    policy = inputs.get("placement_policy") if isinstance(inputs, Mapping) else None
    try:
        policy = json.loads(policy) if isinstance(policy, str) else policy
    except (ValueError, TypeError):
        return None
    if not isinstance(policy, Mapping):
        return None
    kind = policy.get("kind")
    if kind == "runpod" and capability_id in ("vibecomfy.run", _RUNPOD_CLAIM_CAPABILITY_ID):
        return capability_id, policy
    if capability_id != "vibecomfy.run" or not isinstance(kind, str) or kind in ("local", "attached"):
        return None
    # A kind alone is not a machine binding. No unpinned task may opt into
    # interruption handling or inherit the RunPod capacity wait convention.
    ref, digest = policy.get("machine_ref"), policy.get("pack_digest")
    if (re.fullmatch(r"[a-z][a-z0-9_-]*", kind) and isinstance(ref, str)
            and re.fullmatch(r"[a-z][a-z0-9_-]*\." + re.escape(kind) + r"@[^#]+#[a-f0-9]{12}", ref)
            and isinstance(digest, str) and re.fullmatch(r"[a-f0-9]{64}", digest)
            and policy.get("lifecycle") in ("retained", "per_call") and type(policy.get("paid")) is bool
            and isinstance(policy.get("engine"), str) and policy["engine"]):
        return capability_id, policy
    return None


def _capacity_policy(placement: tuple[str, Mapping[str, Any]] | None) -> Mapping[str, Any] | None:
    if placement is None or placement[1]["kind"] != "runpod":
        return None
    capability_id, policy = placement
    if capability_id == _RUNPOD_CLAIM_CAPABILITY_ID:
        paid = policy.get("paid_consent")
        return paid if isinstance(paid, Mapping) else None
    return policy


def _runpod_generation_policy(
    task: Mapping[str, Any], *, allow_direct_spec: bool = False,
) -> Mapping[str, Any] | None:
    return _capacity_policy(_generation_placement(task, allow_direct_spec=allow_direct_spec))


class _GenerationFollow:
    """Latch the first executable spec, even for local or unrelated tasks."""

    def __init__(self, task_id: str, run_id: str):
        self.task_id, self.run_id = task_id, run_id
        self.captured = False
        self.kind: str | None = None
        self.capacity: dict[str, Any] | None = None

    def observe(self, task: Mapping[str, Any]) -> None:
        if self.captured:
            return
        spec = task_executable_spec(task) or task.get("spec")
        if not isinstance(spec, Mapping) or "capability_id" not in spec:
            return
        self.captured = True
        if task.get("task_id", self.task_id) != self.task_id or task.get("run_id", self.run_id) != self.run_id:
            return
        placement = _generation_placement(task, allow_direct_spec=True)
        if placement is not None:
            self.kind = placement[1]["kind"]
            policy = _capacity_policy(placement)
            if policy is not None:
                self.capacity = dict(policy)


def _wait_for_kernel_task(
    client: Any,
    *,
    task_id: str,
    run_id: str,
    timeout_seconds: float,
    poll_seconds: float,
    read_managed_outputs: bool = False,
    expects_outputs: bool = False,
    owner_tick: Any | None = None,
    initial_task: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], bool, str]:
    """Follow a task, cancelling only its admitted remote generation on caller Ctrl-C."""
    follow = _GenerationFollow(task_id, run_id)
    if isinstance(initial_task, Mapping):
        follow.observe(initial_task)

    def observed(task: Mapping[str, Any]) -> None:
        # The loop always receives a callable. Feed the follow state from the tick so a
        # replaced loop still latches the placement, and forward a caller tick if given.
        follow.observe(task)
        if owner_tick is not None:
            owner_tick(task)

    try:
        return _wait_for_kernel_task_loop(
            client, task_id=task_id, run_id=run_id, timeout_seconds=timeout_seconds,
            poll_seconds=poll_seconds, read_managed_outputs=read_managed_outputs,
            expects_outputs=expects_outputs, owner_tick=observed, follow=follow)
    except KeyboardInterrupt as interrupt:
        cancel = getattr(getattr(client, "tasks", None), "cancel", None)
        if follow.kind is not None and callable(cancel):
            label = "RunPod" if follow.kind == "runpod" else follow.kind
            note = f"{label} task cancellation was not confirmed; inspect this task before retrying."
            try:
                result = cancel(task_id, idempotency_key=f"{follow.kind}-interrupt-{uuid.uuid4().hex}")
                if getattr(result, "ok", True) is False:
                    interrupt.add_note(note)
            except Exception:  # noqa: BLE001 - preserve the interrupt when cancellation fails
                interrupt.add_note(note)
        raise


def _queued_task_holders(task: Mapping[str, Any], *, include_registered: bool = True) -> tuple[list[str], str | None]:
    """Read holder details or the registered host's cross-process busy count."""
    holders: list[str] = []
    for key, value in task.items():
        if "holder" in key and value:
            holders.append(f"{key}={value}")
    details = task.get("waiting_details") or task.get("waiting_reason_details")
    if isinstance(details, Mapping):
        holders.extend(f"waiting_details.{key}={value}" for key, value in details.items() if value)
    if holders or not include_registered:
        return holders, None

    try:
        from astrid.sdk import host_bootstrap
        from astrid.sdk.storage_root import resolve_runtime_data_root

        support_root = resolve_runtime_data_root() / "runtime"
        state_path = support_root / "generic-host.json"
        if state_path.is_file() and not state_path.is_symlink():
            state = host_bootstrap._read_object(state_path)
            if (isinstance(state, Mapping) and state.get("support_root") == str(support_root)
                    and host_bootstrap._registered_host_status(state) == "ours"):
                active = host_bootstrap.host_occupancy(state.get("pid"), support_root)
                if active is not None and active > 0:
                    executor = state.get("executor_id")
                    holders.append(
                        f"registered_host={executor or 'generic pack host'} active_tasks={active}"
                    )
    except Exception:  # noqa: BLE001 - occupancy is a best-effort diagnostic
        pass
    if holders:
        return holders, None
    return [], "registered host occupancy is unavailable or reports no active task"


def _reported_progress(task: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    """The progress the Runtime reports for a task, as one comparable token.

    A caller following a warm job sees its engine's steps because a new step is
    a new observation — not because a heartbeat happened to be due. Read from
    the same place the observation view does, so the two never disagree.
    """
    progress = task.get("progress")
    if not isinstance(progress, Mapping):
        result = task.get("result")
        progress = result.get("progress") if isinstance(result, Mapping) else None
    if not isinstance(progress, Mapping) or not progress:
        return ()
    return tuple(sorted((str(key), str(value)) for key, value in progress.items()))


def _wait_for_kernel_task_loop(
    client: Any,
    *,
    task_id: str,
    run_id: str,
    timeout_seconds: float,
    poll_seconds: float,
    read_managed_outputs: bool = False,
    expects_outputs: bool = False,
    owner_tick: Any | None = None,
    follow: _GenerationFollow | None = None,
) -> tuple[dict[str, Any], bool, str]:
    """Follow one admitted task until completion, failure, or requested cancellation."""
    if not math.isfinite(float(timeout_seconds)) or timeout_seconds <= 0:
        raise CapabilityValidationError("wait timeout_seconds must be positive")
    if not math.isfinite(float(poll_seconds)) or poll_seconds <= 0:
        raise CapabilityValidationError("wait poll_seconds must be positive")
    tasks = getattr(client, "tasks", None)
    show = getattr(tasks, "show", None)
    if not callable(show):
        raise CapabilityInvocationError(
            "runtime client does not expose task status for synchronous invocation"
        )

    follow = follow or _GenerationFollow(task_id, run_id)
    # A local Runtime can deliver the terminal snapshot itself (SP-15): when the
    # client exposes the reviewed wait, the caller blocks on one committed
    # observation instead of sleeping between status reads. A Runtime without it
    # (the rented path, or an older pin) keeps the existing one-second poll.
    wait = getattr(tasks, "wait", None)
    supports_wait = getattr(tasks, "supports_wait", None)
    event_wait = bool(callable(wait) and callable(supports_wait) and supports_wait())
    wait_cursor = None
    wait_snapshot = None
    started = last_heartbeat = time.monotonic()
    effective_timeout = float(timeout_seconds)
    deadline = started + effective_timeout
    reconnect_attempts = 0

    def reconnect_wait(error):
        """Repair a failed read subscription, never the admitted command.

        Bounded fault-path backoff stays separate from the no-poll warm path.
        Keep the last cursor: a fresh authenticated snapshot repairs missed
        notifications or a changed Runtime instance without another admission.
        """
        nonlocal reconnect_attempts
        code = error.get("code") if isinstance(error, Mapping) else getattr(error, "code", None)
        if not event_wait or code not in {"transport_error", "transport_timeout"}:
            return False
        while reconnect_attempts < 3:
            delay = .05 * 2 ** reconnect_attempts
            if deadline is not None and time.monotonic() + delay >= deadline:
                return False
            reconnect_attempts += 1
            time.sleep(delay)
            try:
                return bool(supports_wait(refresh=True))
            except Exception as exc:  # noqa: BLE001 - a refused refresh probe decides whether to retry
                if getattr(exc, "code", None) not in {"transport_error", "transport_timeout"}:
                    return False
        return False

    previous = None
    queued_diagnostic_emitted = False
    while True:
        try:
            if event_wait:
                wait_budget = 25.0 if deadline is None else max(0.0, min(25.0, deadline - time.monotonic()))
                observed = wait(task_id, cursor=wait_cursor, timeout_seconds=wait_budget)
            else:
                observed = show(task_id)
        except Exception as exc:
            if reconnect_wait(exc):
                continue
            return {
                "ok": False,
                "run_id": run_id,
                "kernel_run_id": run_id,
                "kernel_task_id": task_id,
                "error": {
                    "code": "task_status_unavailable",
                    "message": "render task status could not be read",
                    "details": {"error_type": type(exc).__name__},
                },
            }, False, ""
        observed_ok = bool(getattr(observed, "ok", isinstance(observed, Mapping)))
        data = getattr(observed, "data", observed if isinstance(observed, Mapping) else None)
        if not observed_ok or not isinstance(data, Mapping):
            error = getattr(observed, "error", None)
            if hasattr(error, "as_dict"):
                error = error.as_dict()
            if reconnect_wait(error):
                continue
            return {
                "ok": False,
                "run_id": run_id,
                "kernel_run_id": run_id,
                "kernel_task_id": task_id,
                "error": {
                    "code": "task_status_unavailable",
                    "message": "render task status could not be read",
                    "details": dict(error) if isinstance(error, Mapping) else {},
                },
            }, False, ""

        if event_wait:
            wait_snapshot = dict(data)
            if wait_snapshot.get("reason") == "shutdown":
                return {"ok": False, "kernel_task_id": task_id, "run_id": run_id,
                        "error": {"code": "task_status_unavailable",
                                  "message": "Runtime stopped while following the admitted task"}}, False, ""
            wait_cursor = wait_snapshot.get("cursor")
            data = wait_snapshot.get("task")
            if not isinstance(data, Mapping) or not isinstance(wait_cursor, str):
                raise CapabilityInvocationError("Runtime task wait returned an invalid snapshot")
            reconnect_attempts = 0
        task = dict(data)
        follow.observe(task)
        if owner_tick is not None:
            owner_tick(task)
        runpod_policy = follow.capacity
        if runpod_policy is not None and runpod_policy.get("wait_for_capacity", True) is not False:
            capacity_timeout = runpod_policy.get("capacity_timeout_seconds")
            if (capacity_timeout is None and runpod_policy.get("wait_for_capacity") is True
                    and float(timeout_seconds) == 3600.0):
                deadline = None
            elif (type(capacity_timeout) in (int, float) and math.isfinite(capacity_timeout)
                  and capacity_timeout > 0):
                effective_timeout = float(timeout_seconds) + capacity_timeout
                deadline = started + effective_timeout
        state = str(task.get("state") or task.get("status") or "").lower()
        now = time.monotonic()
        reason = task.get("waiting_reason") or task.get("blocked_reason")
        # A new step is a new observation: the caller watching a warm job sees
        # each one the engine reports, not only the ones a heartbeat catches.
        signature = (state, reason, _reported_progress(task))
        queued_diagnostic_due = (
            state in {"queued", "waiting"} and now - started >= 10
            and not queued_diagnostic_emitted
        )
        if signature != previous or now - last_heartbeat >= 60 or queued_diagnostic_due:
            from astrid.core.cli.task_progress import render_observation_line, task_observation

            observation = task_observation(task, kind="progress", followed_for_seconds=now - started,
                                           now=datetime.now(timezone.utc))
            # The wait duration is more useful here than the task's creation age.
            observation["elapsed_seconds"] = max(0, int(now - started))
            line = render_observation_line(observation)
            line += f"  waiting={reason or '-'}"
            if reason == "insufficient_storage":
                root = task.get("realm_root")
                location = f" under {root}" if isinstance(root, str) and root else " in the Runtime realm"
                line += f"; free disk space{location}; the Runtime needs at least 1 GiB free"
            if queued_diagnostic_due or reason in {"waiting_for_worker", "waiting_for_gpu"}:
                holders, unavailable = _queued_task_holders(task, include_registered=queued_diagnostic_due)
                if queued_diagnostic_due or holders:
                    if state in {"queued", "waiting"}:
                        line += "; waiting behind other Runtime work (it starts when that finishes)"
                    line += "; current executor occupancy: " + (
                        ", ".join(holders) if holders else str(unavailable)
                    )
                    queued_diagnostic_emitted = True
                else:
                    line += "; inspect running tasks for the resource holder"
            if now - last_heartbeat >= 60:
                placement = "RunPod task" if runpod_policy is not None else "task"
                line = f"Still following {placement} {task_id}: " + line
                last_heartbeat = now
            print(line, file=sys.stderr, flush=True)
        previous = signature
        attempt_id = str(task.get("attempt_id") or "")
        if state in {"succeeded", "completed"}:
            settled = task.get("result")
            settled = dict(settled) if isinstance(settled, Mapping) else {}
            output_rows = settled.get("outputs")
            completed = {
                "ok": True,
                "run_id": run_id,
                "kernel_run_id": run_id,
                "kernel_task_id": task_id,
                "kernel_attempt_id": attempt_id,
                "state": "completed",
                "task": task,
                "result": settled,
                "outputs": {
                    "artifacts": list(output_rows)
                    if isinstance(output_rows, list)
                    else []
                },
            }
            if read_managed_outputs:
                if event_wait:
                    page = wait_snapshot.get("managed_outputs")
                    managed_outputs = page.get("items") if isinstance(page, Mapping) else None
                    read_error = None
                    if not isinstance(managed_outputs, list):
                        read_error = {"code": "managed_output_readback_invalid",
                                      "message": "Runtime task wait returned an invalid output page",
                                      "details": {"task_id": task_id}}
                    elif expects_outputs and not managed_outputs:
                        read_error = {"code": "managed_outputs_unsettled",
                                      "message": (f"task {task_id} is terminal but its committed "
                                                  f"snapshot lists no managed outputs"),
                                      "details": {"task_id": task_id}}
                else:
                    managed_outputs, read_error = _settle_task_managed_outputs(
                        client, task_id, expects_outputs=expects_outputs,
                    )
                if read_error is not None:
                    if read_error.get("code") == "managed_outputs_unsettled":
                        raise CapabilityInvocationError(
                            str(read_error["message"]),
                            details=dict(read_error["details"]),
                        )
                    completed["error"] = read_error
                    completed["ok"] = False
                    return completed, False, attempt_id
                completed["managed_outputs"] = managed_outputs or []
            return completed, True, attempt_id
        if state in {"failed", "cancelled", "cancel_requested"}:
            settled = task.get("result")
            settled = dict(settled) if isinstance(settled, Mapping) else {}
            failure = settled.get("error")
            if isinstance(failure, Mapping):
                message = str(failure.get("message") or f"render task {state}")
            else:
                message = str(failure or f"render task {state}")
            return {
                "ok": False,
                "run_id": run_id,
                "kernel_run_id": run_id,
                "kernel_task_id": task_id,
                "kernel_attempt_id": attempt_id,
                "state": state,
                "task": task,
                "error": {
                    "code": f"task_{state}",
                    "message": message,
                    "details": {"state": state, "result": settled},
                },
            }, False, attempt_id

        # Runtime preserves unresolved attempt custody after lease expiry.
        # Such a task will not become terminal merely by polling it longer.
        # Use the same task read; never redispatch an accepted external job.
        lease_expiry = task.get("lease_expires_at")
        expired = False
        if state in {"running", "provider_state_unknown"} and attempt_id and isinstance(lease_expiry, str):
            try:
                parsed_expiry = datetime.fromisoformat(lease_expiry.replace("Z", "+00:00"))
                expired = parsed_expiry.tzinfo is not None and parsed_expiry <= datetime.now(timezone.utc)
            except ValueError:
                pass
        if expired:
            recovery_command = f"astrid tasks cancel {task_id}"
            return {
                "ok": False,
                "run_id": run_id,
                "kernel_run_id": run_id,
                "kernel_task_id": task_id,
                "kernel_attempt_id": attempt_id,
                "state": "reconciliation_required",
                "task": task,
                "error": {
                    "code": "task_reconciliation_required",
                    "message": (
                        f"task {task_id}, attempt {attempt_id}: lease expired with unresolved custody; "
                        f"reconciliation required. Recover with: {recovery_command}"
                    ),
                    "details": {
                        "task_id": task_id,
                        "attempt_id": attempt_id,
                        "state": state,
                        "lease_expires_at": lease_expiry,
                        "recovery_command": recovery_command,
                    },
                },
            }, False, attempt_id

        remaining = deadline - now if deadline is not None else float(poll_seconds)
        if deadline is not None and remaining <= 0:
            return {
                "ok": False,
                "run_id": run_id,
                "kernel_run_id": run_id,
                "kernel_task_id": task_id,
                "kernel_attempt_id": attempt_id,
                "state": state or "unknown",
                "task": task,
                "error": {
                    "code": "task_wait_timeout",
                    "message": (
                        f"task {task_id} was still queued behind other Runtime work when the wait ran out; "
                        f"it has not run yet, so no frames exist. Follow it with: astrid tasks follow {task_id}"
                        if state in {"queued", "waiting"} else
                        "render task did not reach a terminal state before the wait timeout"
                    ),
                    "details": {
                        "state": state or "unknown",
                        "timeout_seconds": effective_timeout,
                    },
                },
            }, False, attempt_id
        if not event_wait:
            time.sleep(min(float(poll_seconds), remaining, max(0.001, 60.0 - (now - last_heartbeat))))


def _observe_task_invocation(
    client: Any,
    *,
    capability_id: str,
    capability_type: str,
    native_kind: str,
    task_id: str,
    run_id: str,
    initial_raw_result: Mapping[str, Any] | None = None,
    initial_task: Mapping[str, Any] | None = None,
    initial_error: Mapping[str, Any] | None = None,
    initial_ok: bool = True,
    attempt_id: str = "",
    wait: bool = False,
    timeout_seconds: float = 3600.0,
    poll_seconds: float = 1.0,
    read_managed_outputs: bool = False,
    discover_managed_outputs: bool = True,
    executor_version: str | None = None,
    out: Path | str | None = None,
    project: str | None = None,
    authority_context: Mapping[str, Any] | None = None,
    manifest_path: Path | str | None = None,
    expects_outputs: bool = False,
    replay_info: Mapping[str, Any] | None = None,
    owner_tick: Any | None = None,
) -> InvocationResult:
    """Observe a known Runtime task and build the existing SDK result shape.

    ``initial_raw_result`` can be the admission response or a receipt/legacy
    locator's already-read task. When a legacy locator has no saved DTO, a
    non-waiting observation performs one authorized task read. Waiting always
    uses the same Runtime polling and result construction as fresh invocation.
    A retained prepared owner may activate/retire its exact binding while
    observing. This helper never admits, retries or settles a Runtime task.
    """
    retained = getattr(client, '_generation_task_owners', None)
    if retained is None and owner_tick is not None:
        retained = {}
        client._generation_task_owners = retained
    if owner_tick is not None and initial_ok:
        previous = retained.setdefault(task_id, owner_tick)
        if previous is not owner_tick:
            raise CapabilityInvocationError('prepared task already has a different retained owner')
    elif retained is not None:
        owner_tick = retained.get(task_id)
    raw_result = dict(initial_raw_result) if isinstance(initial_raw_result, Mapping) else None
    ok = bool(initial_ok)
    if raw_result is None and isinstance(initial_task, Mapping):
        attempt_id = str(initial_task.get("attempt_id") or attempt_id)
        raw_result = {
            "ok": True,
            "run_id": run_id,
            "kernel_run_id": run_id,
            "kernel_task_id": task_id,
            "kernel_attempt_id": attempt_id,
            "task": dict(initial_task),
        }
    elif raw_result is None and isinstance(initial_error, Mapping):
        raw_result = {"ok": False, "error": dict(initial_error)}
        ok = False
    if raw_result is None and ok and not wait:
        tasks = getattr(client, "tasks", None)
        show = getattr(tasks, "show", None)
        if not callable(show):
            raise CapabilityInvocationError(
                "runtime client does not expose task status for invocation observation"
            )
        try:
            observed = show(task_id)
        except Exception as exc:
            raw_result = {
                "ok": False,
                "run_id": run_id,
                "kernel_run_id": run_id,
                "kernel_task_id": task_id,
                "error": {
                    "code": "task_status_unavailable",
                    "message": "render task status could not be read",
                    "details": {"error_type": type(exc).__name__},
                },
            }
            ok = False
            observed = None
        observed_ok = bool(getattr(observed, "ok", isinstance(observed, Mapping)))
        data = getattr(observed, "data", observed if isinstance(observed, Mapping) else None)
        if observed is None:
            pass
        elif observed_ok and isinstance(data, Mapping):
            raw_result = {
                "ok": True,
                "run_id": run_id,
                "kernel_run_id": run_id,
                "kernel_task_id": task_id,
                "kernel_attempt_id": str(data.get("attempt_id") or ""),
                "task": dict(data),
            }
            attempt_id = str(data.get("attempt_id") or attempt_id)
        else:
            error = getattr(observed, "error", None)
            if hasattr(error, "as_dict"):
                error = error.as_dict()
            raw_result = {
                "ok": False,
                "run_id": run_id,
                "kernel_run_id": run_id,
                "kernel_task_id": task_id,
                "error": {
                    "code": "task_status_unavailable",
                    "message": "render task status could not be read",
                    "details": dict(error) if isinstance(error, Mapping) else {},
                },
            }
            ok = False
    elif raw_result is None:
        raw_result = {"ok": False}

    if wait and ok:
        raw_result, ok, waited_attempt_id = _wait_for_kernel_task(
            client,
            task_id=task_id,
            run_id=run_id,
            timeout_seconds=timeout_seconds,
            poll_seconds=poll_seconds,
            read_managed_outputs=read_managed_outputs,
            expects_outputs=expects_outputs,
            owner_tick=owner_tick,
            initial_task=raw_result.get("task"),
        )
        if waited_attempt_id:
            attempt_id = waited_attempt_id
        if replay_info is not None:
            raw_result = {**dict(raw_result), "replayed": dict(replay_info)}

    raw_result = dict(raw_result)
    if not wait and ok and owner_tick is not None:
        task = raw_result.get('task')
        if not isinstance(task, Mapping):
            observed = client.tasks.show(task_id)
            task = getattr(observed, 'data', observed if isinstance(observed, Mapping) else None)
        if not isinstance(task, Mapping) or task.get('task_id') != task_id or task.get('run_id') != run_id:
            raise CapabilityInvocationError('prepared admission omitted its exact task readback')
        owner_tick(task)
    if not wait:
        observed_task = raw_result.get("task")
        if isinstance(observed_task, Mapping):
            state = str(observed_task.get("state") or observed_task.get("status") or "").lower()
            if state:
                raw_result.setdefault(
                    "state",
                    "completed" if state in {"succeeded", "completed"} else state,
                )
            settled = observed_task.get("result")
            if state in {"succeeded", "completed"}:
                settled = dict(settled) if isinstance(settled, Mapping) else {}
                raw_result.setdefault("result", settled)
                output_rows = settled.get("outputs")
                raw_result.setdefault("outputs", {
                    "artifacts": list(output_rows) if isinstance(output_rows, list) else []
                })
            elif isinstance(settled, Mapping):
                raw_result.setdefault("result", dict(settled))
    observed_task = raw_result.get("task")
    observed_state = str(observed_task.get("state") or observed_task.get("status") or "").lower() if isinstance(observed_task, Mapping) else ""
    if isinstance(observed_task, Mapping) and any(
        observed_task.get(field) is not None and observed_task.get(field) != expected
        for field, expected in (("task_id", task_id), ("run_id", run_id), ("capability_id", capability_id))
    ):
        ok = False
        raw_result["ok"] = False
        raw_result["error"] = {"code": "task_identity_mismatch", "message": "Runtime task identity disagrees with the supplied locator", "details": {"expected_task_id": task_id, "expected_run_id": run_id}}

    settled_success = ok and (wait or (isinstance(authority_context, Mapping) and
                                      observed_state in {"succeeded", "completed"}))
    reference_links = authority_context.get("reference_links") if isinstance(authority_context, Mapping) else None
    if (settled_success and capability_type == "executor" and "managed_outputs" not in raw_result
            and (discover_managed_outputs or read_managed_outputs or reference_links)):
        # Read rows through the shared observer so fresh and resumed tasks
        # expose the same handles. Explicit readback and frozen reference
        # links require success; legacy callers retain optional discovery.
        rows, read_error = _read_task_managed_outputs(client, task_id)
        if read_error is None:
            raw_result["managed_outputs"] = rows or []
        elif read_managed_outputs or reference_links:
            raw_result["ok"] = False
            raw_result["error"] = read_error
            ok = False
    if ok and settled_success and isinstance(raw_result.get("managed_outputs"), list):
        # Each row carries its handle and, for result media, a viewable local
        # copy-on-write view (deterministic per digest).
        from .media_handles import annotate_output_rows

        raw_result["managed_outputs"] = annotate_output_rows(client, project, raw_result["managed_outputs"])
    if settled_success and ok and reference_links:
        from .media_handles import link_outputs_to_references

        raw_result["reference_links"] = link_outputs_to_references(
            client, str(project), reference_links, task_id=task_id, run_id=run_id,
            output_rows=[row for row in raw_result.get("managed_outputs") or [] if isinstance(row, Mapping)],
        )
    if executor_version is not None:
        raw_result.setdefault("executor_version", executor_version)
    raw_result.setdefault("kernel_run_id", run_id)
    raw_result.setdefault("kernel_task_id", task_id)
    raw_result.setdefault("kernel_attempt_id", attempt_id)
    discovered_manifest = (
        str(manifest_path)
        if manifest_path
        else _discover_invocation_manifest_path(raw_result, out=out)
    )
    if (
        wait
        and ok
        and capability_id == "rendering.timeline_visualize"
        and isinstance(authority_context, Mapping)
        and authority_context.get("mode") in {"filmstrip", "input_only", "composed_capture"}
    ):
        discovered_manifest = _materialize_filmstrip_outputs(
            raw_result,
            client,
            project=project,
        )
        _cap_filmstrip_cache(raw_result, project=project)

    error = raw_result.get("error")
    sdk_error = (
        {
            **dict(error),
            "sdk_error": "CapabilityRuntimeError",
            "sdk_category": "runtime",
        }
        if isinstance(error, Mapping)
        else None
    )
    run_id_raw = raw_result.get("run_id")
    run_root_raw = raw_result.get("run_root")
    executor_version_raw = raw_result.get("executor_version")
    return InvocationResult(
        capability_id=capability_id,
        capability_type=capability_type,
        native_kind=native_kind,
        ok=ok,
        error=sdk_error,
        manifest_path=discovered_manifest,
        raw_result=raw_result,
        run_id=run_id_raw if isinstance(run_id_raw, str) and run_id_raw else run_id,
        run_root=(
            str(Path(run_root_raw).expanduser().resolve())
            if isinstance(run_root_raw, str) and run_root_raw
            else None
        ),
        outputs=_invocation_outputs(
            raw_result,
            manifest_path=discovered_manifest,
            capability_id=capability_id,
        ),
        executor_version=(
            executor_version_raw
            if isinstance(executor_version_raw, str) and executor_version_raw
            else None
        ),
        kernel_run_id=run_id,
        kernel_task_id=task_id,
        kernel_attempt_id=attempt_id,
        replayed=replay_info is not None,
        replayed_task_id=str(replay_info["task_id"]) if replay_info is not None else None,
        replayed_from=str(replay_info["created_at"]) if replay_info is not None else None,
    )


def observe_task_invocation(
    client: Any,
    *,
    capability_id: str,
    capability_type: str,
    native_kind: str,
    task_id: str,
    run_id: str,
    attempt_id: str | None = None,
    wait: bool = True,
    timeout_seconds: float = 3600.0,
    poll_seconds: float = 1.0,
    read_managed_outputs: bool = False,
    executor_version: str | None = None,
    manifest_path: str | None = None,
) -> InvocationResult:
    """Read one caller-supplied Runtime locator through the SDK result path.

    This is a read-only compatibility seam for callers that already possess a
    task/run locator. It never admits, retries, or settles a task; a locator is
    not evidence that an admission happened or that the observed task matches.
    Runtime's response must match the supplied identity before success is
    returned.

    With ``wait=False``, ``ok`` means the task read succeeded; inspect the
    observed task state before treating the underlying work as complete.
    """
    required = {
        "capability_id": capability_id,
        "capability_type": capability_type,
        "native_kind": native_kind,
        "task_id": task_id,
        "run_id": run_id,
    }
    if not all(isinstance(value, str) and value for value in required.values()):
        raise CapabilityValidationError(
            "task observation requires non-empty capability and task/run identities"
        )
    if attempt_id is not None and (not isinstance(attempt_id, str) or not attempt_id):
        raise CapabilityValidationError("attempt_id must be a non-empty string when supplied")
    if not isinstance(wait, bool) or not isinstance(read_managed_outputs, bool):
        raise CapabilityValidationError("wait and read_managed_outputs must be booleans")
    observed = _observe_task_invocation(
        client,
        capability_id=capability_id,
        capability_type=capability_type,
        native_kind=native_kind,
        task_id=task_id,
        run_id=run_id,
        attempt_id=attempt_id or "",
        wait=wait,
        timeout_seconds=timeout_seconds,
        poll_seconds=poll_seconds,
        read_managed_outputs=read_managed_outputs,
        executor_version=executor_version,
        manifest_path=manifest_path,
    )
    if not observed.ok:
        return observed
    task = observed.raw_result.get("task") if isinstance(observed.raw_result, Mapping) else None
    observed_task_id = (
        task.get("task_id", task.get("id")) if isinstance(task, Mapping) else None
    )
    observed_run_id = task.get("run_id") if isinstance(task, Mapping) else None
    observed_attempt_id = task.get("attempt_id") if isinstance(task, Mapping) else None
    observed_capability_id = task.get("capability_id") if isinstance(task, Mapping) else None
    if (
        observed_task_id != task_id
        or observed_run_id != run_id
        or (attempt_id is not None and observed_attempt_id != attempt_id)
        or (
            isinstance(observed_capability_id, str)
            and observed_capability_id != capability_id
        )
    ):
        error = {
            "code": "task_identity_mismatch",
            "message": "Runtime task identity disagrees with the supplied locator",
            "details": {
                "expected_task_id": task_id,
                "expected_run_id": run_id,
                "expected_attempt_id": attempt_id,
                "expected_capability_id": capability_id,
            },
        }
        raw_result = dict(observed.raw_result)
        raw_result["ok"] = False
        raw_result["error"] = error
        return InvocationResult(
            capability_id=observed.capability_id,
            capability_type=observed.capability_type,
            native_kind=observed.native_kind,
            ok=False,
            error=error,
            manifest_path=observed.manifest_path,
            raw_result=raw_result,
            run_id=run_id,
            run_root=observed.run_root,
            outputs=observed.outputs,
            executor_version=observed.executor_version,
            kernel_run_id=run_id,
            kernel_task_id=task_id,
            kernel_attempt_id=attempt_id or "",
        )
    if not wait and read_managed_outputs:
        state = str(task.get("state") or task.get("status") or "").lower()
        if state in {"succeeded", "completed"}:
            managed_outputs, read_error = _read_task_managed_outputs(client, task_id)
            if read_error is not None:
                raw_result = dict(observed.raw_result)
                raw_result["ok"] = False
                raw_result["error"] = read_error
                return InvocationResult(
                    capability_id=observed.capability_id,
                    capability_type=observed.capability_type,
                    native_kind=observed.native_kind,
                    ok=False,
                    error=read_error,
                    manifest_path=observed.manifest_path,
                    raw_result=raw_result,
                    run_id=observed.run_id,
                    run_root=observed.run_root,
                    outputs=observed.outputs,
                    executor_version=observed.executor_version,
                    kernel_run_id=run_id,
                    kernel_task_id=task_id,
                    kernel_attempt_id=attempt_id or "",
                )
            raw_result = dict(observed.raw_result)
            raw_result["managed_outputs"] = managed_outputs or []
            observed = InvocationResult(
                capability_id=observed.capability_id,
                capability_type=observed.capability_type,
                native_kind=observed.native_kind,
                ok=True,
                error=observed.error,
                manifest_path=observed.manifest_path,
                raw_result=raw_result,
                run_id=observed.run_id,
                run_root=observed.run_root,
                outputs=_invocation_outputs(
                    raw_result,
                    manifest_path=observed.manifest_path,
                    capability_id=capability_id,
                ),
                executor_version=observed.executor_version,
                kernel_run_id=run_id,
                kernel_task_id=task_id,
                kernel_attempt_id=observed.kernel_attempt_id or attempt_id or "",
            )
    return observed


def _resume_receipt_invocation(receipt, *, client, wait, timeout_seconds, poll_seconds, owner_tick=None):
    """Observe a frozen admission before any live manifest/preflight resolution."""
    result = receipt.recover_task()
    metadata = receipt.data["metadata"]
    locator = receipt.data["locator"] or {}
    run_id, task_id = locator.get("run_id", ""), locator.get("task_id", "")
    attempt_id = ""
    if result.ok:
        task = result.data if isinstance(result.data, Mapping) else None
        raw_error = None
    else:
        task = None
        raw_error = result.error.as_dict()
    return _observe_task_invocation(
        client,
        capability_id=metadata["capability_id"],
        capability_type=metadata["capability_type"],
        native_kind=metadata["native_kind"],
        task_id=task_id,
        run_id=run_id,
        initial_task=task,
        initial_error=raw_error,
        initial_ok=bool(result.ok),
        attempt_id=attempt_id,
        wait=wait,
        timeout_seconds=timeout_seconds,
        poll_seconds=poll_seconds,
        read_managed_outputs=bool(metadata.get("read_managed_outputs")),
        discover_managed_outputs=bool(metadata.get("discover_managed_outputs", False)),
        executor_version=metadata.get("executor_version"),
        out=metadata.get("out"),
        project=metadata.get("project"),
        authority_context=metadata.get("authority_context"),
        owner_tick=owner_tick,
    )


def _invoke_bridge_child(
    capability: Any, *, registries: Any, inputs: dict[str, Any], bridge: Any,
    child_key: str | None, wait: bool, timeout_seconds: float, poll_seconds: float,
    stage: str | None = None, input_refs: list[Mapping[str, Any]] | None = None,
    generation_intent: Mapping[str, Any] | None = None,
    execution_request: Mapping[str, Any] | None = None,
) -> InvocationResult:
    """Use only attempt-scoped admission/readback, preserving SDK result DTOs."""
    from types import SimpleNamespace

    from astrid.core.foundation.hash import executor_definition_digest

    from ._child_bridge import (
        _BridgeRejected,
        _BridgeReplyTimeout,
        _BridgeTimeout,
        _child_request,
        _child_status_error,
        _ChildOutputBinding,
        _valid_id,
        _validate_output_page,
        _validate_publication_readback,
    )

    digest = executor_definition_digest(registries[0].get(capability.id))
    request = _child_request(capability, inputs, digest="sha256:" + digest, child_key=child_key,
                             wait=wait, timeout_seconds=timeout_seconds, poll_seconds=poll_seconds,
                             stage=stage, input_refs=input_refs, generation_intent=generation_intent,
                             execution_request=execution_request)
    try:
        data = bridge.submit(request)
    except _BridgeRejected as exc:
        error = {**exc.error, "sdk_error": "CapabilityRuntimeError", "sdk_category": "runtime"}
        return InvocationResult(capability_id=capability.id, capability_type=capability.capability_type,
                                native_kind=capability.native_kind, ok=False, error=error,
                                raw_result={"ok": False, "error": exc.error}, executor_version=digest)
    if (not isinstance(data, Mapping) or not _valid_id(data.get("task_id"))
            or not _valid_id(data.get("run_id"))):
        bridge.close()
        raise CapabilityInvocationError("child bridge admission returned an incomplete task resource")
    run_id, task_id = data["run_id"], data["task_id"]
    attempt_id = str(data.get("attempt_id") or "")
    raw = {"ok": True, "run_id": run_id, "kernel_run_id": run_id,
           "kernel_task_id": task_id, "kernel_attempt_id": attempt_id, "task": dict(data)}
    ok = True
    if wait:
        deadline = time.monotonic() + float(timeout_seconds)
        latest_status: Mapping[str, Any] = data
        protocol_error: CapabilityInvocationError | None = None

        def validate_status(observed: Any) -> None:
            nonlocal protocol_error
            protocol_error = _child_status_error(observed, task_id=task_id, run_id=run_id, close=bridge.close)
            if protocol_error is not None:
                raise protocol_error

        def status(observed_id: str) -> Any:
            nonlocal latest_status
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return latest_status
            try:
                observed = bridge.status(request["child_key"], observed_id,
                                         timeout_seconds=remaining)
            except _BridgeRejected as exc:
                return SimpleNamespace(ok=False, data=None, error=exc.error)
            except _BridgeTimeout as exc:
                if isinstance(exc.__cause__, _BridgeReplyTimeout):
                    validate_status(exc.__cause__.data)
                if exc.observed_at >= deadline:
                    return latest_status
                raise
            validate_status(observed)
            latest_status = observed
            return observed

        def read_outputs(observed_id: str) -> Any:
            try:
                rows = bridge.outputs(request["child_key"], observed_id,
                                      timeout_seconds=max(0.000001, deadline - time.monotonic()))
                if not _valid_id(latest_status.get("attempt_id")):
                    raise ValueError("invalid settled child attempt")
                return _validate_output_page(rows, task_id=task_id, run_id=run_id,
                                             attempt_id=latest_status["attempt_id"])
            except _BridgeRejected as exc:
                return SimpleNamespace(ok=False, data=None, error=exc.error)
            except ValueError as exc:
                bridge.close()
                raise CapabilityInvocationError("child bridge returned foreign or invalid outputs") from exc

        read_client = SimpleNamespace(tasks=SimpleNamespace(show=status, list_managed_outputs=read_outputs))
        raw, ok, waited_attempt = _wait_for_kernel_task(
            read_client, task_id=task_id, run_id=run_id, timeout_seconds=timeout_seconds,
            poll_seconds=poll_seconds, read_managed_outputs=True,
        )
        if protocol_error is not None:
            raise protocol_error
        if waited_attempt:
            attempt_id = waited_attempt
        settled = raw.get("result", {})
        payload = settled.get("payload", {}) if isinstance(settled, Mapping) else {}
        if ok and isinstance(payload, Mapping) and "action_result" in payload:
            from .actions import validate_action_output_definition

            validate_action_output_definition(capability.definition, payload["action_result"])
    base_outputs = _invocation_outputs(raw, manifest_path=None, capability_id=capability.id)
    if wait and ok and stage is not None and "publication_readback" in latest_status:
        try:
            evidence = _validate_publication_readback(latest_status["publication_readback"],
                task_id=task_id, run_id=run_id, attempt_id=attempt_id,
                managed_outputs=base_outputs.get("managed_outputs", []))
        except ValueError as exc:
            bridge.close()
            raise CapabilityInvocationError("child publication readback is invalid") from exc
        raw.update({key: evidence[key] for key in ("task", "result", "managed_outputs")})
    raw["executor_version"] = digest
    error = raw.get("error")
    result = InvocationResult(
        capability_id=capability.id, capability_type=capability.capability_type,
        native_kind=capability.native_kind, ok=ok,
        error={**error, "sdk_error": "CapabilityRuntimeError", "sdk_category": "runtime"}
        if isinstance(error, Mapping) else None,
        raw_result=raw, run_id=run_id, outputs=base_outputs,
        executor_version=digest, kernel_run_id=run_id,
        kernel_task_id=task_id, kernel_attempt_id=attempt_id,
    )
    if wait and ok:
        object.__setattr__(result, "_child_output_binding",
                           _ChildOutputBinding(result, bridge, request["child_key"]))
    return result


_AUDIO_TTS_PASSTHROUGH_INPUTS = frozenset({"voice", "rate", "volume", "pitch", "provider"})
_AUDIO_TTS_IGNORED_INPUTS = frozenset({"mode", "model", "execution"})


def _openai_image_reference_ports(inputs: Mapping[str, Any]) -> dict[str, Any]:
    """Freeze the public reference order into existing scalar CAS file ports."""
    values = dict(inputs)
    reference = values.pop("image_ref", None)
    if reference is None:
        return values
    references = reference if isinstance(reference, (list, tuple)) else [reference]
    if not 1 <= len(references) <= 16:
        raise CapabilityValidationError("OpenAI image_ref requires between 1 and 16 references")
    if any(f"image_ref_{index:02d}" in values for index in range(16)):
        raise CapabilityValidationError("OpenAI image_ref cannot be mixed with scalar reference ports")
    for index, item in enumerate(references):
        if item is None:
            raise CapabilityValidationError("OpenAI references must not contain null values")
        values[f"image_ref_{index:02d}"] = item
    return values


def _prepare_openai_image_inputs(
    capability: Any, inputs: Mapping[str, Any], *, client: Any,
) -> dict[str, Any]:
    """Authenticate managed bytes before expanding jobs or deriving admission intent."""
    from astrid.core.execution.managed_inputs import managed_file_digest
    from astrid.core.generation.backends.openai import normalize_request, validate_reference_bytes

    values = dict(inputs)
    unknown = set(values) - {str(port.name) for port in capability.inputs}
    if unknown:
        raise CapabilityValidationError(f"OpenAI request contains undeclared inputs: {', '.join(sorted(unknown))}")
    if values.get("execution", "openai") != "openai":
        raise CapabilityValidationError("OpenAI image execution must be openai")
    metadata = capability.definition.get("metadata", {})
    limits = metadata.get("storage_input_max_bytes", {})
    files: list[tuple[str, str, int, Mapping[str, Any]]] = []
    seen_references: set[str] = set()
    for port in capability.inputs:
        name = str(port.name)
        if str(port.type).lower() != "file" or values.get(name) is None:
            continue
        descriptor = values[name]
        if not isinstance(descriptor, Mapping):
            raise CapabilityValidationError(f"OpenAI {name} requires a managed descriptor with size_bytes")
        try:
            digest = managed_file_digest(descriptor, name)
        except ValueError as exc:
            raise CapabilityValidationError(str(exc)) from exc
        size = descriptor.get("size_bytes")
        limit = limits.get(name)
        if (type(size) is not int or size < 1 or type(limit) is not int
                or size > limit):
            raise CapabilityValidationError(f"OpenAI {name} has an invalid or oversized size_bytes")
        if name.startswith("image_ref_"):
            if digest in seen_references:
                raise CapabilityValidationError("OpenAI references must use distinct managed objects")
            seen_references.add(digest)
        files.append((name, digest, size, descriptor))

    reader = getattr(getattr(client, "media", None), "read_bytes", None)
    if files and not callable(reader):
        raise CapabilityValidationError("OpenAI managed inputs require the Runtime object reader")
    prompt_bytes = None
    for name, digest, size, descriptor in files:
        try:
            data = reader(digest)
        except Exception as exc:
            raise CapabilityValidationError(f"OpenAI managed input {name!r} could not be authenticated") from exc
        if (type(data) is not bytes or len(data) != size
                or hashlib.sha256(data).hexdigest() != digest.removeprefix("sha256:")):
            raise CapabilityValidationError(f"OpenAI managed input {name!r} differs from its digest or size")
        if name == "prompts_file":
            prompt_bytes = data
        else:
            try:
                validate_reference_bytes(data, index=int(name.rsplit("_", 1)[1]))
            except ValueError as exc:
                raise CapabilityValidationError(str(exc)) from exc
    try:
        return normalize_request(values, prompt_bytes=prompt_bytes)
    except ValueError as exc:
        raise CapabilityValidationError(str(exc)) from exc


def _speech_inputs_from_audio_request(inputs: Mapping[str, Any] | None) -> dict[str, Any]:
    """Map generation.generate_audio mode=tts onto generation.generate_speech.

    ``text`` is the exact spoken words; ``prompt`` is accepted as an alias
    because audio callers use it for the main text input.  ``model`` and
    ``execution`` select a music backend and are ignored for speech.
    """
    request = dict(inputs or {})
    unsupported = sorted(set(request) - _AUDIO_TTS_PASSTHROUGH_INPUTS - _AUDIO_TTS_IGNORED_INPUTS - {"text", "prompt"})
    if unsupported:
        raise CapabilityValidationError(
            "generation.generate_audio mode=tts accepts text, voice, rate, volume, pitch and provider; "
            f"unsupported input(s): {', '.join(unsupported)}"
        )
    text = request.get("text")
    prompt = request.get("prompt")
    if text is not None and prompt is not None and text != prompt:
        raise CapabilityValidationError("mode=tts received conflicting text and prompt; pass only text")
    spoken = text if text is not None else prompt
    if not isinstance(spoken, str) or not spoken.strip():
        raise CapabilityValidationError("mode=tts requires non-empty text (the exact words to speak)")
    speech: dict[str, Any] = {"text": spoken}
    for key in _AUDIO_TTS_PASSTHROUGH_INPUTS:
        if key in request:
            speech[key] = request[key]
    return speech


def invoke(
    capability_id: str,
    *,
    kind: Any,
    project_root: str | Path | None = None,
    extra_pack_roots: tuple[str, ...] = (),
    banodoco_config: Any | None = None,
    active_theme: str | Path | None = None,
    include_missing_roots: bool = False,
    out: Path | str | None = None,
    project: str | None = None,
    inputs: Mapping[str, Any] | None = None,
    execution_request: ExecutionRequest | Mapping[str, Any] | None = None,
    idempotency_context: Mapping[str, Any] | None = None,
    idempotency_key: str | None = None,
    child_delegation: Mapping[str, Any] | None = None,
    child_key: str | None = None,
    stage: str | None = None,
    input_refs: list[Mapping[str, Any]] | None = None,
    outputs: Mapping[str, Any] | None = None,
    brief: Path | str | None = None,
    dry_run: bool = False,
    check_binaries: bool = False,
    python_exec: str | None = None,
    verbose: bool = False,
    argv: tuple[str, ...] = (),
    orchestrator_args: tuple[str, ...] = (),
    registry: Any | None = None,
    client: Any | None = None,
    wait: bool = False,
    timeout_seconds: float = 3600.0,
    poll_seconds: float = 1.0,
    rerun: bool = False,
    _include_internal: bool = False,
    _internal_dispatch_token: object | None = None,
    recovery_path: Path | str | None = None,
    resume: bool = False,
    read_managed_outputs: bool = False,
    variant_context: Mapping[str, Any] | None = None,
    _recovery: Any | None = None,
) -> InvocationResult:
    """Invoke a selected capability through Runtime or the installed host bridge.

    ``child_delegation`` is parent admission policy, outside action inputs.
    Inside an admitted action, a private host bridge handles child calls.
    ``child_key`` identifies one logical child (and requires that bridge);
    omitting it uses a stable key derived from exact capability and inputs.
    ``variant_context`` is the already-resolved generation lineage a published
    result appends to; it is resolved from a ``destination`` (Plan 37 G4) and
    is never read from request inputs.
    """
    from . import _child_bridge

    if idempotency_key is not None and (not isinstance(idempotency_key, str) or not idempotency_key):
        raise CapabilityValidationError("idempotency_key must be a non-empty string")
    child_mode = _child_bridge._bridge is not None or child_key is not None
    if not child_mode and (stage is not None or input_refs is not None):
        raise CapabilityValidationError("staged invocation requires a live child bridge")
    if child_mode and child_delegation is not None:
        raise CapabilityValidationError("child invocation cannot set child_delegation")
    validated_child_policy = _child_bridge._validate_child_policy(child_delegation)
    if child_mode and _child_bridge._bridge is None:
        raise CapabilityInvocationError("child invocation requires a live host bridge")
    if child_mode and any(value is not None for value in (
        idempotency_context, idempotency_key, outputs, project, out, brief, python_exec,
    )):
        raise CapabilityValidationError("child invocation accepts only declared inputs, execution_request and child wait controls")
    if _include_internal and _internal_dispatch_token is not _INTERNAL_DISPATCH_TOKEN:
        raise TypeError("private capabilities can only be invoked through internal dispatch")
    if not isinstance(read_managed_outputs, bool):
        raise CapabilityValidationError("read_managed_outputs must be a boolean")
    if resume and recovery_path is None:
        raise CapabilityValidationError("resume requires recovery_path")
    if recovery_path is not None and _recovery is None:
        if dry_run:
            raise CapabilityValidationError("recovery is unavailable for dry-run previews")
        from .recovery import AdmissionReceipt

        forwarded = {name: value for name, value in locals().items()
                     if name in inspect.signature(invoke).parameters}
        forwarded.pop("forwarded", None)
        forwarded.pop("AdmissionReceipt", None)
        request = {name: forwarded[name] for name in (
            "capability_id", "kind", "project", "inputs", "outputs", "out", "brief",
            "execution_request", "idempotency_context", "project_root", "extra_pack_roots",
            "python_exec", "orchestrator_args", "argv", "read_managed_outputs", "child_delegation",
        )}
        try:
            with AdmissionReceipt(recovery_path, request=request, client=client, resume=resume) as receipt:
                if resume:
                    return _resume_receipt_invocation(receipt, client=client, wait=wait,
                        timeout_seconds=timeout_seconds, poll_seconds=poll_seconds)
                forwarded["_recovery"] = receipt
                forwarded.pop("capability_id")
                return invoke(capability_id, **forwarded)
        except OSError as exc:
            raise CapabilityInvocationError("recovery receipt storage is unavailable") from exc
    try:
        normalized_execution_request = normalize_execution_request(execution_request)
    except ExecutionRequestError as exc:
        raise CapabilityValidationError(str(exc)) from exc
    _client = client
    if capability_id == "rendering.render" and "clip" in (inputs or {}):
        if child_mode or dry_run or _recovery is not None or rerun or any(
            value is not None for value in (outputs, out, brief, execution_request, idempotency_context)
        ):
            raise CapabilityValidationError("clip rendering requires a top-level managed invocation")
        return _invoke_clip_render(
            client, inputs=inputs or {}, project=project, wait=wait,
            timeout_seconds=timeout_seconds, poll_seconds=poll_seconds,
            idempotency_key=idempotency_key, project_root=project_root,
        )
    sdk_module = _sdk_module()
    include_elements = kind == "element"
    from .command_timing import stage as timing_stage

    with timing_stage("capability registries"):
        registries = sdk_module._load_registries(
            project_root=project_root,
            extra_pack_roots=extra_pack_roots,
            banodoco_config=banodoco_config,
            include_missing_roots=include_missing_roots,
            include_elements=include_elements,
            include_internal=_include_internal,
        )
    # Keep the public generation entrypoint while selecting a separately
    # bounded runtime profile for Codex (the cloud profile remains closed).
    if capability_id == "generation.generate_image" and (inputs or {}).get("execution") == "codex":
        capability_id = "generation.generate_image_codex"
    if capability_id == "generation.generate_image" and (
        (inputs or {}).get("execution") == "openai"
        or isinstance((inputs or {}).get("model"), str)
        and (inputs or {})["model"].startswith("gpt-image")
    ):
        capability_id = "generation.generate_image_openai"
    # generation.generate_audio mode=tts is the speech route: it is served by
    # the exact-text Edge TTS executor, not by the music backend.
    if capability_id == "generation.generate_audio" and (inputs or {}).get("mode") == "tts":
        capability_id = "generation.generate_speech"
        inputs = _speech_inputs_from_audio_request(inputs)
    capability = sdk_module.get_capability(
        capability_id,
        kind=kind,
        project_root=project_root,
        extra_pack_roots=extra_pack_roots,
        banodoco_config=banodoco_config,
        include_missing_roots=include_missing_roots,
        _registries=registries,
    )
    if capability.capability_type == "element":
        raise UnsupportedCapabilityError(f"elements are not invokable via the SDK: {capability.id}")

    # The unified action selector resolves a native route before admission.
    # Runtime task kinds and existing SDK result DTOs retain their contracts.
    if kind == "action":
        kind = capability.capability_type

    intent_modality = _generation_capability_modality(capability)
    request_inputs = dict(inputs or {})
    if capability.id == "generation.generate_image_openai":
        request_inputs = _openai_image_reference_ports(request_inputs)
        request_inputs.setdefault("model", "gpt-image-2")
        request_inputs.setdefault("execution", "openai")
        request_inputs.setdefault("mode", "edit" if any(
            request_inputs.get(f"image_ref_{index:02d}") is not None for index in range(16)
        ) else "t2i")
        if child_mode and any(name in request_inputs for name in (
            "generation_intent", "variant_of", "primary",
        )):
            raise CapabilityValidationError(
                "OpenAI child publication intent is host-derived; publication controls are not accepted"
            )
        if child_mode:
            # Child object custody uses the existing scalar identity protocol.
            # The host authenticates the retained bytes and checks their size;
            # media display metadata is not part of that wire descriptor.
            for name in ("prompts_file", *(f"image_ref_{index:02d}" for index in range(16))):
                value = request_inputs.get(name)
                if isinstance(value, Mapping) and ({"digest", "object_id"} & value.keys()):
                    if set(value) - {"digest", "object_id", "filename", "media_type", "size_bytes"}:
                        raise CapabilityValidationError(f"OpenAI child file {name!r} contains unsupported fields")
                    request_inputs[name] = {
                        key: item for key, item in value.items()
                        if key in {"digest", "object_id", "filename"}
                    }
    if capability.id in {"rendering.render", "rendering.timeline_visualize"}:
        from astrid.core.rendering.verified_source import reject_source_keys

        try:
            reject_source_keys(request_inputs)
        except ValueError as exc:
            raise CapabilityValidationError(str(exc)) from exc
    if capability.id == "rendering.render":
        # Apply caller/mode checks before delegated child dispatch as well as
        # top-level preflight. Child file custody still belongs to the bridge.
        _validate_render_input_mode(request_inputs)
    generation_intent: dict[str, Any] | None = None
    if "generation_intent" in request_inputs:
        if intent_modality is None and capability.id != "vibecomfy.run":
            raise CapabilityValidationError(
                "generation_intent is only accepted for generation capabilities"
            )
        if intent_modality is None:
            raw_intent = request_inputs["generation_intent"]
            intent_modality = (
                raw_intent.get("modality")
                if isinstance(raw_intent, Mapping)
                else None
            )
            if intent_modality not in {"image", "video", "audio"}:
                raise CapabilityValidationError(
                    "vibecomfy.run generation_intent must declare image, video, or audio modality"
                )
        generation_intent = _validate_generation_intent(
            request_inputs["generation_intent"],
            modality=intent_modality,
        )
        # Intent is admission metadata, not an executor-facing input port.
        request_inputs.pop("generation_intent")
    elif not dry_run and capability.id != "generation.generate_image_openai":
        generation_intent = _automatic_generation_intent(
            capability,
            request_inputs,
            modality=intent_modality,
        )
        if intent_modality is not None and generation_intent is None:
            raise CapabilityValidationError(
                f"{capability.id} requires explicit generation_intent because its "
                "output cardinality is not safely inferable at admission"
            )

    from .actions import validate_action_inputs

    effective_inputs = dict(request_inputs)
    for port in capability.inputs if hasattr(capability, "inputs") else ():
        if port.name not in effective_inputs and port.default is not None:
            effective_inputs[port.name] = port.default
    if capability.id == "generation.generate_image_openai" and child_mode:
        # ``count`` becomes total output cardinality only after host-side
        # expansion. Do not turn a manifest default into a caller count/n.
        for name in ("count", "n"):
            if name not in request_inputs:
                effective_inputs.pop(name, None)
    validate_action_inputs(capability, effective_inputs)

    if child_mode:
        if dry_run or capability.capability_type != "executor" or argv or orchestrator_args:
            raise CapabilityValidationError("child bridge requires an executable action without launcher controls")
        _child_bridge._strict_json(effective_inputs)
        metadata = capability.definition.get("metadata", {})
        repeatable_string_inputs = _repeatable_string_input_names(capability)
        for name, value in effective_inputs.items():
            if type(value) is not list:
                continue
            if name not in repeatable_string_inputs:
                continue
            if any(type(item) is not str for item in value):
                raise CapabilityValidationError(
                    f"child input {name!r} repeatable values must be strings"
                )
        if "action_inputs_schema" not in metadata:
            unknown = set(effective_inputs) - {port.name for port in capability.inputs}
            if unknown:
                raise CapabilityValidationError("child invocation contains undeclared inputs")
            for port in capability.inputs:
                value = effective_inputs.get(port.name)
                if value is None:
                    continue
                if type(value) is list and port.name in repeatable_string_inputs:
                    continue
                accepted = {"string": (str,), "path": (str,), "directory": (str,), "html": (str,),
                            "boolean": (bool,), "integer": (int,), "number": (int, float)}.get(port.type)
                if accepted is not None and type(value) not in accepted:
                    raise CapabilityValidationError(f"child input {port.name!r} must match declared {port.type} type")
        effective_inputs = _validate_manifest_preview_inputs(
            capability, inputs=effective_inputs, orchestrator_args=(),
        )
        # Empty defaults on optional file ports are command-line sentinels,
        # not Runtime object identities. Leave omitted files out of child
        # admission; the executor still applies its manifest defaults.
        for port in capability.inputs:
            if (str(port.type).lower() == "file" and not port.required
                    and port.name not in request_inputs and port.default == ""
                    and effective_inputs.get(port.name) == ""):
                effective_inputs.pop(port.name)
        return _invoke_bridge_child(
            capability, registries=registries, inputs=effective_inputs,
            bridge=_child_bridge._bridge, child_key=child_key,
            wait=wait, timeout_seconds=timeout_seconds, poll_seconds=poll_seconds,
            stage=stage, input_refs=input_refs, generation_intent=generation_intent if stage else None,
            execution_request=normalized_execution_request,
        )

    if isinstance(project, str) and not project.strip():
        project = None
    project_scope = _project_scope(capability)
    if not dry_run and project is None and project_scope == "required":
        project = _runtime_selected_project(_client)
        if project is None:
            from astrid.core.project.guidance import format_project_required_guidance

            raise CapabilityPreconditionError(
                format_project_required_guidance(
                    operation=f"{capability.capability_type} invocation"
                )
            )

    # Media handles (reference names, prior outputs, digests) and the
    # generation ``references=[{ref, role}]`` sugar resolve here, inside the
    # project, to the same managed descriptors callers hand-build.
    from .media_handles import apply_media_handles

    request_inputs, media_lineage, reference_links = apply_media_handles(
        _client,
        project,
        capability,
        request_inputs,
        resolve=_client is not None and bool(project),
    )

    # Validate the public selector/format contract before the runner can
    # create a ledger row or spawn a subprocess.  The runner repeats these
    # checks for direct CLI callers, but SDK callers should get the same
    # actionable typed error at admission time.
    invocation_authority_context: dict[str, Any] | None = None
    invocation_admission_metadata: dict[str, Any] | None = None
    invocation_storage_estimate: dict[str, int] | None = None
    if idempotency_context is not None:
        if not isinstance(idempotency_context, Mapping):
            raise CapabilityValidationError("idempotency_context must be an object")
        invocation_authority_context = _json_safe_mapping(dict(idempotency_context))
    if capability.id == "generation.generate_image_openai" and not dry_run:
        from astrid.core.generation.storage_policy import OPENAI_IMAGE_STORAGE_POLICY

        request_inputs = _prepare_openai_image_inputs(capability, request_inputs, client=_client)
        invocation_storage_estimate = OPENAI_IMAGE_STORAGE_POLICY.estimate
        if generation_intent is None:
            generation_intent = _automatic_generation_intent(
                capability, request_inputs, modality=intent_modality,
            )
        if generation_intent is None:
            raise CapabilityValidationError("OpenAI output cardinality is not safely inferable")
        selectors = [selector for group in generation_intent["groups"] for selector in group["selectors"]]
        if (len(selectors) != request_inputs["count"]
                or sorted(selector["ordinal"] for selector in selectors) != list(range(request_inputs["count"]))):
            raise CapabilityValidationError("OpenAI generation_intent differs from the expanded output cardinality")
    if capability.id == "generation.generate_image_codex":
        _validate_manifest_preview_inputs(capability, inputs=request_inputs, orchestrator_args=())
        count = request_inputs.get("count", 1)
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= 4:
            raise CapabilityValidationError("Codex count must be an integer between 1 and 4")
        invocation_storage_estimate = {"scratch_bytes": 536870912, "output_bytes": 269484032}
    # These are managed-authority checks, not manifest checks.  A dry-run is
    # intentionally limited to the source ledger and therefore cannot inspect
    # a project tree or materialize a render snapshot.
    if not dry_run:
        if capability.id == "rendering.timeline_visualize":
            inputs = dict(inputs or {})
            preview = inputs.get("authoring_preview")
            if preview is not None:
                if not isinstance(preview, Mapping):
                    raise CapabilityValidationError("authoring_preview must be a frozen candidate artifact")
                # Keep the authored task data identical to what preflight projects.
                inputs["authoring_preview"] = _json_safe_mapping(preview)
            invocation_authority_context = _validate_timeline_visualize_inputs(
                inputs,
                project=project,
                project_root=project_root,
                out=out,
                _client=_client,
            )
            if invocation_authority_context.get("mode") == "revision_diff":
                inputs = dict(inputs or {})
                inputs["revision_diff"] = invocation_authority_context["revision_diff"]
            transcript_input = invocation_authority_context.get("transcript_input")
            if transcript_input is not None:
                inputs = dict(inputs or {})
                if inputs.get("transcript.json") not in (None, ""):
                    raise CapabilityValidationError(
                        "transcript input is host-owned; config.app.transcript supplies the CAS object"
                    )
                inputs["transcript.json"] = transcript_input
            if invocation_authority_context.get("mode") in {"filmstrip", "input_only", "composed_capture", "scene_only"}:
                # Only preflight may turn a successful project-owned render
                # into a file input. Public paths were rejected above.
                inputs = dict(inputs or {})
                authority_snapshot = (
                    invocation_authority_context.get("filmstrip_snapshot")
                    or invocation_authority_context.get("input_snapshot")
                    or invocation_authority_context.get("capture_snapshot")
                    or {}
                )
                inputs["project_slug"] = authority_snapshot["project_slug"]
                if invocation_authority_context.get("mode") == "filmstrip":
                    inputs["rendered_video"] = {
                        "digest": invocation_authority_context["video_digest"],
                        "object_id": invocation_authority_context["video_object_id"],
                    }
                authority_json = json.dumps(
                    invocation_authority_context, sort_keys=True, separators=(",", ":"),
                    ensure_ascii=False,
                )
                # The authority embeds the whole frozen timeline snapshot (1-2 MB),
                # which used to be inlined twice per task and copied into the run
                # and the admission receipt. Store the authority and the
                # snapshot's timeline and registry as managed objects instead;
                # the host materializes them as the executor's input files.
                # Runtime must see a canonical capture before publishing it;
                # objectifying authority first hides its binding from admission.
                capture_authority = authority_snapshot.get("metadata", {}).get("capture_authority", {})
                canonical_capture = (isinstance(invocation_authority_context.get("capture_snapshot"), Mapping)
                                     and bool(capture_authority.get("parent_revision_id")))
                stored = None if canonical_capture else _store_visualize_objects(
                    _client, project, authority_json, authority_snapshot,
                )
                if stored is None:
                    inputs["filmstrip_authority"] = authority_json  # admission publishes snapshot refs
                else:
                    inputs.update(stored)
                    invocation_authority_context = {
                        **invocation_authority_context,
                        "authority_object": stored["filmstrip_authority"]["digest"],
                    }
            # Preflight may add host-owned transcript/video bindings. Forward
            # those enriched inputs to kernel admission; retaining the initial
            # caller mapping would desynchronize the filmstrip identity guard.
            request_inputs = dict(inputs or {})
        elif capability.id == "rendering.render":
            inputs, invocation_authority_context = _prepare_managed_render_inputs(
                inputs,
                project=project,
                _client=_client,
            )
            # Managed render admission adds the frozen snapshot and authority
            # after the initial request copy above. Keep the task payload in
            # sync so the Runtime host can materialize the attempt-local
            # timeline before expanding the renderer command.
            request_inputs = dict(inputs)
            # No render may carry a streaming budget it was not charged for.
            # File-mode renders have no storage admission, so they never
            # stream; the managed path below re-applies its admitted budget.
            request_inputs = _with_admitted_streaming_budget(request_inputs, 0)
            if invocation_authority_context is not None:
                snapshot = (inputs or {}).get("timeline_snapshot")
                snapshot_config = snapshot.get("config") if isinstance(snapshot, Mapping) else None
                snapshot_registry = snapshot.get("registry") if isinstance(snapshot, Mapping) else None
                if not isinstance(snapshot_config, Mapping) or not isinstance(snapshot_registry, Mapping):
                    raise CapabilityInvocationError(
                        "managed render storage estimation requires the expanded canonical snapshot"
                    )
                from astrid.core.rendering.routing import choose_renderer
                from astrid.core.rendering.storage import (
                    StorageEstimateError,
                    estimate_managed_render_storage,
                    managed_object_sizes,
                    used_effect_asset_sizes,
                )
                from astrid.sdk.pagination import paged_rows

                media_rows = paged_rows(_client.media.list, str(project), limit=50)
                if media_rows is None:
                    raise CapabilityInvocationError(
                        "runtime media listing is unavailable for exact render storage estimation"
                    )
                # Only a whole-timeline Remotion render streams frames. The
                # FFmpeg route renders element clips as alpha windows, which
                # never stream, so it keeps the full frame charge. Alpha
                # timelines (metadata.astrid_layer.alpha, as the storage
                # estimate reads them) never stream either. A routing
                # failure falls back to the full charge, never an undercharge.
                try:
                    routed_to_remotion = (
                        choose_renderer(snapshot_config, remotion_ok=True)[0]
                        == "rendering.remotion"
                    )
                except (ImportError, TypeError, ValueError, KeyError, AttributeError):
                    routed_to_remotion = False
                layer_metadata = snapshot_config.get("metadata")
                layer = (
                    layer_metadata.get("astrid_layer")
                    if isinstance(layer_metadata, Mapping)
                    else None
                )
                is_alpha = isinstance(layer, Mapping) and layer.get("alpha") is True
                streaming_budget = (
                    _render_streaming_memory_budget_bytes()
                    if routed_to_remotion and not is_alpha
                    else 0
                )
                try:
                    exact_object_sizes = managed_object_sizes(snapshot_registry, media_rows)
                    effect_sizes = used_effect_asset_sizes(snapshot_config)
                    storage_estimate = estimate_managed_render_storage(
                        timeline=snapshot_config,
                        registry=snapshot_registry,
                        object_sizes=exact_object_sizes,
                        effect_asset_sizes=effect_sizes,
                        requested_profile=(inputs or {}).get("profile"),
                        review_render=bool((inputs or {}).get("review")),
                        window=(inputs or {}).get("render_window"),
                        streaming_memory_budget_bytes=streaming_budget,
                    )
                except StorageEstimateError as exc:
                    raise CapabilityValidationError(str(exc)) from exc
                _assert_render_disk_preflight(storage_estimate)
                # The renderer streams only with the budget admission charged
                # for, carried in its own backend namespace. It never reads its
                # host's environment, and a caller cannot supply a budget.
                request_inputs = _with_admitted_streaming_budget(
                    request_inputs, streaming_budget
                )
                invocation_admission_metadata = {
                    "storage_estimate": storage_estimate,
                    "runtime_enforced": True,
                }
                invocation_storage_estimate = {
                    "scratch_bytes": int(storage_estimate["estimated_scratch_bytes"]),
                    "output_bytes": int(storage_estimate["estimated_output_bytes"]),
                }

    # Generation requests have a single read-only preflight for both dry-run
    # and live invocation.  This keeps generic ``sdk.invoke`` from accepting
    # an impossible model/mode/backend cell (or FLF request missing its end
    # frame) and discovering the problem only after kernel admission.
    modality = _GENERATION_MODALITY_BY_CAPABILITY.get(str(capability.id))
    if modality is not None:
        model_registry = sdk_module._load_model_registry(
            project_root=project_root,
            extra_pack_roots=extra_pack_roots,
        )
        from astrid.core.generation.preflight import (
            require_local_generation_readiness,
            validate_generation_request,
        )

        if capability.id == "generation.generate_image":
            recipe = request_inputs.get("shot_generation_recipe")
            if recipe is not None:
                from astrid.packs.generation.actions.generate_image.task_adapter import (
                    GenerateImageAdapterError,
                    validate_shot_generation_recipe,
                )

                try:
                    validate_shot_generation_recipe(
                        recipe,
                        model=request_inputs.get("model"),
                        mode=request_inputs.get("mode"),
                        execution=request_inputs.get("execution"),
                        resolved_settings=request_inputs,
                    )
                except GenerateImageAdapterError as exc:
                    raise CapabilityValidationError(str(exc)) from exc

        model_entry, _mode_spec = validate_generation_request(
            model_registry,
            model=request_inputs.get("model"),
            mode=request_inputs.get("mode"),
            execution=request_inputs.get("execution"),
            inputs=request_inputs,
            modality=modality,
            **({"required_features": ()} if capability.id == "generation.generate_image_openai" else {}),
        )
        if request_inputs.get("execution") == "local":
            require_local_generation_readiness(
                model_entry,
                request_inputs["mode"],
                python_executable=python_exec,
            )

    # Ledger exemption: dry_run never admitted.  The preview is built from the
    # already resolved manifest DTO and does not import either runner or any
    # local project/run authority.
    if dry_run:
        try:
            raw_result, preview_ok = _manifest_dry_run_result(
                capability,
                inputs=request_inputs,
                outputs=outputs,
                brief=brief,
                python_exec=python_exec,
                out=out,
                orchestrator_args=tuple(orchestrator_args),
            )
        except AstridSDKError:
            raise
        except Exception as exc:
            mapped = _sdk_error_from_exception(exc)
            if mapped is not None:
                raise mapped from exc
            raise CapabilityInvocationError(
                f"failed to invoke {capability.capability_type} {capability.id!r}"
            ) from exc
        error = raw_result.get("error") if isinstance(raw_result.get("error"), Mapping) else None
        manifest_path = None
        run_id_raw = None
        run_root_raw = None
        executor_version_raw = raw_result.get("executor_version")
        return InvocationResult(
            capability_id=capability.id,
            capability_type=capability.capability_type,
            native_kind=capability.native_kind,
            ok=preview_ok,
            error=error,
            manifest_path=manifest_path,
            raw_result=raw_result,
            run_id=run_id_raw if isinstance(run_id_raw, str) and run_id_raw else None,
            run_root=str(Path(run_root_raw).expanduser().resolve())
            if isinstance(run_root_raw, str) and run_root_raw
            else None,
            outputs={},
            executor_version=executor_version_raw
            if isinstance(executor_version_raw, str) and executor_version_raw
            else None,
            kernel_run_id=None,
            kernel_task_id=None,
            kernel_attempt_id=None,
        )

    if _recovery is not None and capability.capability_type != "executor":
        raise CapabilityValidationError("recovery requires a Runtime task executor")

    if capability.capability_type == "orchestrator":
        if validated_child_policy is not None:
            raise CapabilityValidationError("child_delegation requires a Runtime-admitted executor action")
        # The Runtime task registry is the executor/worker surface.  A
        # parent orchestrator is the public launcher that coordinates those
        # registered child tasks and owns the caller's output directory.
        return _invoke_local_orchestrator(
            capability,
            project=project,
            inputs=request_inputs,
            outputs=outputs,
            out=out,
            brief=brief,
            python_exec=python_exec,
            verbose=verbose,
            orchestrator_args=tuple(orchestrator_args),
        )

    # Project requirements were resolved above. Public knowledge reads may
    # enter the same runtime admission path without a project association.
    kernel_capability_version: str | None = None
    if capability.capability_type == "executor":
        from astrid.core.foundation.hash import executor_definition_digest

        executor_registry, _, _ = registries
        kernel_capability_version = executor_definition_digest(executor_registry.get(capability.id))
        invocation_authority_context = dict(invocation_authority_context or {})
        invocation_authority_context["executor_version"] = kernel_capability_version
        if capability.id == "rendering.render":
            # This is an additional freshness witness. Runtime still requires
            # its own registered host identity before reusing a completed task.
            invocation_authority_context["render_toolchain_digest"] = _render_reuse_toolchain_digest()
        if media_lineage:
            # Receipted with the task: which handle (and reference) fed each port.
            invocation_authority_context["media_handles"] = media_lineage
        if reference_links:
            invocation_authority_context["reference_links"] = reference_links
    kr = kt = ka = ""
    try:
        # Keep the private seam backwards-compatible for callers that replace
        # it with a narrow test double, while still forwarding an explicitly
        # composed registry for long-lived clients.  ``None`` means the
        # kernel will build its normal standard composition; passing it as a
        # keyword adds no information and needlessly breaks older doubles.
        kernel_kwargs: dict[str, Any] = {
            "kind": kind,
            "project": project,
            "inputs": request_inputs,
            "outputs": outputs,
            "out": out,
            "brief": brief,
            "python_exec": python_exec,
            "orchestrator_args": tuple(orchestrator_args),
            "extra_pack_roots": extra_pack_roots,
            "idempotency_context": invocation_authority_context,
            "admission_metadata": invocation_admission_metadata,
            "storage_estimate": invocation_storage_estimate,
        }
        if idempotency_key is not None:
            kernel_kwargs["idempotency_key"] = idempotency_key
        if _recovery is not None:
            kernel_kwargs["_recovery"] = _recovery
            kernel_kwargs["_recovery_metadata"] = {
                "capability_id": capability.id, "capability_type": capability.capability_type,
                "native_kind": capability.native_kind, "executor_version": kernel_capability_version,
                "discover_managed_outputs": False,
                "read_managed_outputs": capability.capability_type == "executor"
                    and (read_managed_outputs or intent_modality is not None),
                "out": str(out) if out is not None else None, "project": project,
                "authority_context": invocation_authority_context,
            }
        if generation_intent is not None:
            kernel_kwargs["generation_intent"] = generation_intent
        if variant_context is not None:
            kernel_kwargs["variant_context"] = variant_context
        if normalized_execution_request is not None:
            kernel_kwargs["execution_request"] = normalized_execution_request
        if validated_child_policy is not None:
            kernel_kwargs["child_delegation"] = validated_child_policy
        if registry is not None:
            kernel_kwargs["registry"] = registry
        if rerun:
            kernel_kwargs["rerun"] = True
        kr, kt, ka, mpath, raw_result, ok, _ = _kernel_invoke(
            capability,
            **kernel_kwargs,
            _client=_client,
        )
        replay_info = raw_result.get("replayed") if isinstance(raw_result, Mapping) else None
        expects_outputs = _capability_declares_outputs(capability)
        return _observe_task_invocation(
            _client,
            capability_id=capability.id,
            capability_type=capability.capability_type,
            native_kind=capability.native_kind,
            task_id=kt,
            run_id=kr,
            initial_raw_result=raw_result if isinstance(raw_result, Mapping) else None,
            initial_ok=ok,
            attempt_id=ka,
            wait=wait,
            timeout_seconds=timeout_seconds,
            poll_seconds=poll_seconds,
            # A declared output must be listable before the task reports ok (F-053).
            read_managed_outputs=(
                capability.capability_type == "executor"
                and (read_managed_outputs or intent_modality is not None)
            ) or expects_outputs,
            expects_outputs=expects_outputs,
            replay_info=replay_info,
            discover_managed_outputs=_recovery is None,
            executor_version=kernel_capability_version,
            out=out,
            project=project,
            authority_context=invocation_authority_context,
            manifest_path=mpath,
        )
    except AstridSDKError:
        raise
    except Exception as exc:
        mapped = _sdk_error_from_exception(exc)
        if mapped is not None:
            raise mapped from exc
        raise CapabilityInvocationError(
            f"failed to invoke {capability.capability_type} {capability.id!r}: "
            f"{type(exc).__name__}: {_redact_message(str(exc))}",
            details={
                "cause_type": type(exc).__name__,
                "cause_message": _redact_message(str(exc)),
                "kernel_run_id": kr if isinstance(kr, str) and kr else None,
                "kernel_task_id": kt if isinstance(kt, str) and kt else None,
                "kernel_attempt_id": ka if isinstance(ka, str) and ka else None,
            },
        ) from exc


def invoke_result(
    capability_id: str,
    *,
    kind: Any,
    **kwargs: Any,
) -> InvocationResult:
    """Invoke while keeping typed preflight failures in the result contract.

    ``invoke`` remains the exception-oriented API for callers that want typed
    recovery branches.  Maker-facing agents that need one uniform JSON-safe
    branch can use this sibling: validation/precondition failures raised before
    kernel admission become an ``InvocationResult(ok=False)`` with the same
    ``error`` mapping used by a post-admission failure.  No run, task, staging
    directory, network call, or provider request is created by this adapter.
    """

    if "_include_internal" in kwargs:
        raise TypeError("_include_internal is reserved for Astrid's private dispatch")
    return _invoke_result(capability_id, kind=kind, include_internal=False, kwargs=kwargs)


def _invoke_internal_result(
    capability_id: str,
    *,
    kind: Any,
    **kwargs: Any,
) -> InvocationResult:
    """Invoke a private backend used by a canonical product operation."""
    return _invoke_result(capability_id, kind=kind, include_internal=True, kwargs=kwargs)


def _invoke_result(
    capability_id: str,
    *,
    kind: Any,
    include_internal: bool,
    kwargs: Mapping[str, Any],
) -> InvocationResult:
    try:
        return invoke(
            capability_id,
            kind=kind,
            _include_internal=include_internal,
            _internal_dispatch_token=(
                _INTERNAL_DISPATCH_TOKEN if include_internal else None
            ),
            **dict(kwargs),
        )
    except AstridSDKError as exc:
        category = getattr(exc, "category", "invocation")
        error = {
            "type": type(exc).__name__,
            "message": str(exc),
            "sdk_error": type(exc).__name__,
            "sdk_category": category,
        }
        details = getattr(exc, "details", None)
        if isinstance(details, Mapping) and details:
            error["details"] = _json_safe(dict(details))
            if category == "validation":
                error["validation"] = _json_safe(dict(details))
        return InvocationResult(
            capability_id=capability_id,
            capability_type=kind if kind in ("executor", "orchestrator") else "executor",
            native_kind="unknown",
            ok=False,
            error=error,
            raw_result={"ok": False, "error": error},
            run_id=details.get("kernel_run_id") if isinstance(details, Mapping) else None,
            kernel_run_id=details.get("kernel_run_id") if isinstance(details, Mapping) else None,
            kernel_task_id=details.get("kernel_task_id") if isinstance(details, Mapping) else None,
            kernel_attempt_id=details.get("kernel_attempt_id") if isinstance(details, Mapping) else None,
        )
