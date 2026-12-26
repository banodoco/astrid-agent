"""Public SDK DTOs and JSON-safe result helpers."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from ._child_bridge import _ChildOutputBinding

from astrid.core.contracts.exec_error import ExecError
from astrid.core.contracts.schema import CapabilityHandle, Output, Port

from .exceptions import (
    AstridSDKError,
    CapabilityEventLogError,
    CapabilityInvocationError,
    CapabilityLeaseError,
    CapabilityMissingInputError,
    CapabilityPreconditionError,
    CapabilityRuntimeError,
    CapabilityValidationError,
)

CapabilityType = Literal["executor", "orchestrator", "element"]


def _json_safe(value: Any) -> Any:
    """Return a recursively JSON-safe copy of *value*."""
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, ExecError):
        return {
            "code": value.code,
            "type": value.type,
            "message": value.message,
            "recovery": value.recovery,
        }
    to_dict = getattr(value, "to_dict", None)
    if callable(to_dict):
        return _json_safe(to_dict())
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (set, frozenset)):
        # Sets are accepted by a few repeatable SDK inputs for parity with
        # the CLI, but their iteration order is hash-seed dependent.  Emit a
        # sorted JSON array so result.to_dict() is both serializable and
        # stable across fresh Python processes.
        return [
            _json_safe(item)
            for item in sorted(value, key=lambda item: (type(item).__name__, str(item)))
        ]
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if is_dataclass(value):
        return {field.name: _json_safe(getattr(value, field.name)) for field in fields(value)}
    return value


def _json_safe_mapping(value: Any) -> dict[str, Any]:
    payload = _json_safe(value)
    if not isinstance(payload, dict):
        raise TypeError(f"expected mapping payload, got {type(payload).__name__}")
    return payload


@dataclass(frozen=True)
class Capability:
    """Public inspectable capability DTO."""

    id: str
    capability_type: CapabilityType
    native_kind: str
    handle: CapabilityHandle
    inputs: tuple[Port, ...] = ()
    outputs: tuple[Output, ...] = ()
    schema: Mapping[str, Any] = field(default_factory=dict)
    defaults: Mapping[str, Any] = field(default_factory=dict)
    definition: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return _json_safe_mapping(
            {
                "id": self.id,
                "capability_type": self.capability_type,
                "native_kind": self.native_kind,
                "handle": self.handle,
                "inputs": self.inputs,
                "outputs": self.outputs,
                "schema": self.schema,
                "defaults": self.defaults,
                "definition": self.definition,
            }
        )


@dataclass(frozen=True)
class DiscoveryResult:
    """Grouped public capability inventory."""

    executors: tuple[Capability, ...] = ()
    orchestrators: tuple[Capability, ...] = ()
    elements: tuple[Capability, ...] = ()
    capabilities: tuple[Capability, ...] = ()
    packs: tuple[Mapping[str, Any], ...] = ()
    generation_backends: tuple[Mapping[str, Any], ...] = ()
    element_kinds: tuple[Mapping[str, Any], ...] = ()
    generation_features: tuple[Mapping[str, Any], ...] = ()
    generation_modes: tuple[Mapping[str, Any], ...] = ()
    actions: tuple[Capability, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return _json_safe_mapping(
            {
                "actions": self.actions,
                "executors": self.executors,
                "orchestrators": self.orchestrators,
                "elements": self.elements,
                "capabilities": self.capabilities,
                "packs": self.packs,
                "generation_backends": self.generation_backends,
                "element_kinds": self.element_kinds,
                "generation_features": self.generation_features,
                "generation_modes": self.generation_modes,
            }
        )


@dataclass(frozen=True)
class MaterializedChildOutput:
    """Verified child descriptor and its host-selected local source path.

    ``filename`` is relative to the parent attempt and may include directories.
    The host chooses the flat Runtime registration filename separately.
    """

    output: Mapping[str, Any]
    filename: str

    def producer_file(self) -> dict[str, str]:
        """Return the existing producer-file input descriptor for this source.

        Pass the local attempt-relative ``filename`` through unchanged with
        its ``media_type`` and ``output_port`` for a subsequent child input.
        """
        return {"filename": self.filename, "media_type": self.output["media_type"],
                "output_port": self.output["output_port"]}

    def to_dict(self) -> dict[str, Any]:
        return {"output": dict(self.output), "filename": self.filename}


@dataclass(frozen=True)
class InvocationResult:
    """Public normalized execution result DTO."""

    capability_id: str
    capability_type: CapabilityType
    native_kind: str
    ok: bool
    error: Mapping[str, Any] | None = None
    manifest_path: str | None = None
    raw_result: Mapping[str, Any] = field(default_factory=dict)
    run_id: str | None = None
    run_root: str | None = None
    outputs: Mapping[str, Any] = field(default_factory=dict)
    executor_version: str | None = None
    kernel_run_id: str | None = None
    kernel_task_id: str | None = None
    kernel_attempt_id: str | None = None
    # True when the Runtime returned an earlier task for identical admission
    # (idempotent replay) instead of starting a new one.
    replayed: bool = False
    replayed_task_id: str | None = None
    replayed_from: str | None = None
    # Plan 37 G4: the ``destination`` result block, set after settlement by
    # ``astrid.sdk.generation._apply_destination``.
    destination: Mapping[str, Any] | None = None
    _child_output_binding: _ChildOutputBinding | None = field(
        default=None, init=False, repr=False, compare=False,
    )

    def materialize_output(self, association_id: str) -> MaterializedChildOutput:
        """Materialize one verified output of this successful awaited child.

        The originating inherited bridge selects the destination. Each call,
        including repeats, asks the host to revalidate the exact association.
        """
        if self.ok is not True or self._child_output_binding is None:
            raise CapabilityValidationError("materialization requires a successful awaited child result")
        return self._child_output_binding.materialize(self, association_id)

    def __str__(self) -> str:
        """One line per output: port[n], its handle, and a viewable local path."""
        head = f"{self.capability_id} {'ok' if self.ok else 'FAILED'}" + (f"  run {self.run_id}" if self.run_id else "")
        if self.replayed:
            head += f"\n  replayed task {self.replayed_task_id} from {self.replayed_from}"
        if not self.ok:
            message = (self.error or {}).get("message") if isinstance(self.error, Mapping) else self.error
            return f"{head}\n  error: {message}"
        lines = [head]
        rows = [row for row in self.outputs.get("managed_outputs") or []
                if isinstance(row, Mapping) and row.get("role") not in {"thumbnail", "log"}]
        # Port, then ordinal: sprites[0..7] read in order, not in settlement order.
        rows.sort(key=lambda row: (str(row.get("output_port") or ""), int(row.get("ordinal") or 0)))
        for row in rows:
            label = f"{row.get('output_port')}[{row.get('ordinal', 0)}]"
            handle = row.get("handle")
            if not handle and self.run_id and row.get("output_port"):
                handle = f"run:{self.run_id}/{row.get('output_port')}#{row.get('ordinal', 0)}"
            lines.append(f"  {label:<22} {handle or row.get('digest')}  {row.get('path') or ''}".rstrip())
        return "\n".join(lines)

    def raise_for_error(self) -> InvocationResult:
        """Raise a :class:`CapabilityRuntimeError` when the task did not succeed.

        ``sdk.invoke(..., wait=True)`` returns normally for a failed task (``ok`` is
        False); call this right after the invoke so a failure stops the script.
        Returns ``self`` on success so it can be chained.
        """
        if self.ok:
            return self
        message = (self.error or {}).get("message") if isinstance(self.error, Mapping) else None
        if not message:
            raw_error = self.raw_result.get("error")
            if isinstance(raw_error, Mapping):
                message = raw_error.get("message")
        if not isinstance(message, str) or not message:
            message = "task did not succeed; inspect it with python3 -m astrid tasks"
        where = f" (run {self.run_id})" if self.run_id else ""
        raise CapabilityRuntimeError(f"{self.capability_id} FAILED{where}: {message}")

    def output_rows(self, port: str | None = None) -> list[dict[str, Any]]:
        """Return managed output rows for *port*, ordered by ordinal.

        With no port, select the first result port. Thumbnail rows are kept
        out of ordinary result selection unless the caller asks for them.
        Each returned row is also a media handle for the next invocation.
        """
        rows = [
            dict(row) for row in (self.outputs.get("managed_outputs") or [])
            if isinstance(row, Mapping)
        ]
        if port is None:
            port = next(
                (row.get("output_port") for row in rows if row.get("role") == "result"),
                None,
            )
        return sorted(
            (
                row for row in rows
                if row.get("output_port") == port
                and row.get("role") != "log"
                and (port == "thumbnail" or row.get("role") != "thumbnail")
            ),
            key=lambda row: int(row.get("ordinal") or 0),
        )

    def output(self, port: str | None = None, n: int = 0) -> dict[str, Any]:
        """Return the *n*-th managed output row for *port*."""
        rows = self.output_rows(port)
        if not 0 <= n < len(rows):
            available = sorted({
                f"{row.get('output_port')}[{row.get('role')}]"
                for row in (self.outputs.get("managed_outputs") or [])
                if isinstance(row, Mapping)
            })
            raise LookupError(
                f"no output {port or '(result)'}[{n}] on this result "
                f"({len(rows)} matching row(s)); ports: "
                f"{', '.join(available) or 'none; invoke with wait=True'}"
            )
        return rows[n]

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "capability_id": self.capability_id,
            "capability_type": self.capability_type,
            "native_kind": self.native_kind,
            "ok": self.ok,
            "error": self.error,
            "manifest_path": self.manifest_path,
            "run_id": self.run_id,
            "run_root": self.run_root,
            "outputs": self.outputs,
            "executor_version": self.executor_version,
            "raw_result": self.raw_result,
            "kernel_run_id": self.kernel_run_id,
            "kernel_task_id": self.kernel_task_id,
            "kernel_attempt_id": self.kernel_attempt_id,
        }
        # Plan 37 R2.2: carry the destination block on the wire when one was set,
        # so ``--no-wait --json`` and every ``to_dict()`` caller see it. Omitted
        # entirely when absent, keeping today's receipt shape unchanged.
        if self.destination is not None:
            payload["destination"] = self.destination
        return _json_safe_mapping(payload)


_MANAGED_OUTPUT_FIELDS = (
    "association_id",
    "project_id",
    "run_id",
    "task_id",
    "attempt_id",
    "output_port",
    "group_key",
    "variant_key",
    "selector",
    "object_id",
    "digest",
    "manifest_ref",
    "size",
    "filename",
    "media_type",
    "ordinal",
    "role",
    "producer",
    "provenance",
    "durability",
    "state",
    "version",
    "lifecycle",
    "generation_id",
    "regeneration",
    "coverage",
    "expires_at",
    "pinned_at",
    "lease_id",
    "lease_owner",
    "lease_expires_at",
    "lifecycle_updated_at",
)
_MANAGED_OUTPUT_IDENTITY_FIELDS = (
    "association_id",
    "run_id",
    "task_id",
    "attempt_id",
    "output_port",
    "selector",
    "ordinal",
    "role",
    "filename",
    "media_type",
    "size",
    "digest",
    "durability",
)


def _managed_output_source(value: Any) -> Mapping[str, Any] | None:
    """Return an explicit managed-output row, never a generic output."""
    if isinstance(value, Mapping):
        source = value
    elif is_dataclass(value):
        source = {field.name: getattr(value, field.name) for field in fields(value)}
    else:
        return None
    if not all(field in source for field in _MANAGED_OUTPUT_IDENTITY_FIELDS):
        return None
    return source


def _managed_output_to_result_output(value: Any) -> Any:
    """Map one typed row into the existing manifest output entry shape."""
    source = _managed_output_source(value)
    if source is None:
        return value
    return {
        field: _json_safe(source[field])
        for field in _MANAGED_OUTPUT_FIELDS
        if field in source
    }


def _managed_generation_output_rows(
    raw_result: Mapping[str, Any],
) -> list[dict[str, Any]] | None:
    """Select only managed rows explicitly joined to a generation."""
    raw_outputs = raw_result.get("managed_outputs")
    if not isinstance(raw_outputs, list):
        return None
    mapped: list[dict[str, Any]] = []
    for output in raw_outputs:
        source = _managed_output_source(output)
        if source is None or source.get("generation_id") is None:
            continue
        result_output = _managed_output_to_result_output(output)
        if isinstance(result_output, dict):
            mapped.append(result_output)
    return mapped


def _normalize_generation_payload(
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    """Normalize explicit rows already carried by a result manifest."""
    normalized = dict(payload)
    manifest = payload.get("manifest")
    if not isinstance(manifest, Mapping):
        return normalized
    outputs = manifest.get("outputs")
    if not isinstance(outputs, list):
        return normalized
    mapped = [_managed_output_to_result_output(output) for output in outputs]
    if all(mapped_output is output for mapped_output, output in zip(mapped, outputs)):
        return normalized
    normalized_manifest = dict(manifest)
    normalized_manifest["outputs"] = mapped
    normalized["manifest"] = normalized_manifest
    return normalized


def _join_managed_generation_outputs(
    payload: Mapping[str, Any],
    managed_outputs: list[dict[str, Any]],
) -> dict[str, Any]:
    """Join rows, replacing legacy copies of the same deliverable."""
    normalized = _normalize_generation_payload(payload)
    manifest = normalized.get("manifest")
    normalized_manifest = dict(manifest) if isinstance(manifest, Mapping) else {}
    outputs = normalized_manifest.get("outputs")
    existing_outputs = list(outputs) if isinstance(outputs, list) else []
    def identity_details(output: Any) -> dict[str, Any] | None:
        if not isinstance(output, Mapping):
            return None
        association_id = output.get("association_id")
        name = output.get("output_port", output.get("name"))
        if name is None:
            return None
        digest = output.get("digest") or output.get("content_hash") or ""
        try:
            ordinal = int(output["ordinal"]) if "ordinal" in output else None
        except (TypeError, ValueError):
            return None
        selector = output.get("selector")
        selector = selector if isinstance(selector, Mapping) else {}
        return {
            "association_id": str(association_id) if association_id else None,
            "output_port": str(name),
            "group_key": output.get("group_key", selector.get("group_key")),
            "variant_key": output.get("variant_key", selector.get("variant_key")),
            "ordinal": ordinal,
            "digest": str(digest),
        }

    def matches(left: dict[str, Any], right: dict[str, Any]) -> bool:
        if left["output_port"] != right["output_port"]:
            return False
        for field in ("group_key", "variant_key", "ordinal", "digest"):
            left_value = left[field]
            right_value = right[field]
            if left_value is not None and right_value is not None and left_value != right_value:
                return False
        return True

    joined = list(existing_outputs)
    for output in managed_outputs:
        managed = identity_details(output)
        if managed is None:
            joined.append(output)
            continue
        if managed["association_id"] and any(
            (existing := identity_details(item)) is not None
            and existing["association_id"] == managed["association_id"]
            for item in joined
        ):
            continue
        legacy_matches = [
            index
            for index, item in enumerate(joined)
            if (existing := identity_details(item)) is not None
            and existing["association_id"] is None
            and matches(existing, managed)
        ]
        if legacy_matches:
            # A managed association is the canonical copy of this deliverable;
            # replace legacy manifest rows so their stale local paths cannot win.
            joined[legacy_matches[0]] = output
            for index in reversed(legacy_matches[1:]):
                del joined[index]
            continue
        if any(
            (existing := identity_details(item)) is not None
            and existing["association_id"] is not None
            and matches(existing, managed)
            for item in joined
        ):
            continue
        joined.append(output)
    normalized_manifest["outputs"] = joined
    normalized["manifest"] = normalized_manifest
    # The executor's local spool is removed after Runtime settlement. A
    # managed row is canonical, but it is not a caller-local materialization.
    normalized["image_paths"] = []
    normalized["run_dir"] = None
    return normalized


def _sdk_exception_from_payload(error: Mapping[str, Any] | None) -> AstridSDKError:
    if error and isinstance(error.get('issues'), list) and error['issues']:
        issue = error['issues'][0]
        if isinstance(issue, Mapping):
            details = issue.get('details')
            error = {**(details if isinstance(details, Mapping) else {}),
                     'message': issue.get('message')}
    message = "generation invocation failed"
    if error:
        raw_message = error.get("message")
        if isinstance(raw_message, str) and raw_message:
            message = raw_message
    sdk_error_name = error.get("sdk_error") if error else None
    if isinstance(sdk_error_name, str):
        exc_type = globals().get(sdk_error_name)
        if isinstance(exc_type, type) and issubclass(exc_type, AstridSDKError):
            return exc_type(message)
    sdk_category = error.get("sdk_category") if error else None
    if sdk_category == "validation":
        return CapabilityValidationError(message)
    if sdk_category == "missing_input":
        return CapabilityMissingInputError(message)
    if sdk_category == "precondition":
        return CapabilityPreconditionError(message)
    if sdk_category == "runtime":
        return CapabilityRuntimeError(message)
    if sdk_category == "lease":
        return CapabilityLeaseError(message)
    if sdk_category == "event_log":
        return CapabilityEventLogError(message)
    return CapabilityInvocationError(message)


def _load_generation_result_type() -> tuple[str, Any]:
    from astrid.core.generation import GENERATION_RESULT_KEY
    from astrid.core.generation.backends.base import GenerationResult

    return GENERATION_RESULT_KEY, GenerationResult


def _generation_task_refs(result: InvocationResult) -> dict[str, Any]:
    """Project existing task/CAS references without exposing attempt paths."""
    from copy import deepcopy
    from astrid.core.execution.managed_inputs import managed_file_digest

    def object_ref(value):
        try:
            managed_file_digest(value, 'generation result')
        except ValueError:
            return False
        return True

    raw = result.raw_result if isinstance(result.raw_result, Mapping) else {}
    task = raw.get('task')
    task = task if isinstance(task, Mapping) else {}
    settled = task.get('result') or raw.get('result')
    settled = settled if isinstance(settled, Mapping) else {}
    refs = {'task_id': task.get('task_id') or result.kernel_task_id}
    rows = settled.get('outputs')
    if isinstance(rows, list):
        refs['logs'] = [deepcopy({key: value for key, value in row.items()
                                  if key in _MANAGED_OUTPUT_FIELDS or key == 'size_bytes'})
                        for row in rows if isinstance(row, Mapping) and row.get('role') == 'log']
    settled_payload = settled.get('payload')
    settled_payload = settled_payload if isinstance(settled_payload, Mapping) else {}
    manifest_ref = settled.get('manifest_ref') or settled_payload.get('manifest_ref')
    if isinstance(manifest_ref, Mapping):
        manifest_digest = manifest_ref.get('object_id') or manifest_ref.get('digest')
        if manifest_digest and object_ref(manifest_ref):
            refs['manifest_ref'] = manifest_digest
    elif isinstance(manifest_ref, str) and object_ref(manifest_ref):
        refs['manifest_ref'] = manifest_ref
    association = settled.get('result_manifest')
    if not isinstance(association, Mapping):
        rows = (raw.get('managed_outputs') or result.outputs.get('managed_outputs')
                or settled.get('outputs') or [])
        rows = rows if isinstance(rows, (tuple, list)) else []
        association = next((row for row in rows if isinstance(row, Mapping)
                            and row.get('output_port') == 'result_manifest'), None)
    if not isinstance(association, Mapping):
        association = settled_payload.get('manifest_ref')
    if isinstance(association, Mapping):
        digest = association.get('object_id') or association.get('digest')
        if object_ref(association):
            refs['result_manifest'] = deepcopy({key: value for key, value in association.items()
                                                if key in _MANAGED_OUTPUT_FIELDS})
            refs.setdefault('manifest_ref', digest)

    spec = task.get('spec') or {}
    payload = raw.get('payload') or settled.get('payload') or {}
    manifest = payload.get('manifest') if isinstance(payload, Mapping) else None
    manifest = manifest or settled.get('manifest') or {}
    neutral = (manifest.get('managed_generation_result') or manifest
               if isinstance(manifest, Mapping) else {})
    # Prefer settled input refs to the request's immutable source descriptor.
    # Runtime task resources wrap the admitted envelope in spec.spec.
    admitted = spec.get('spec') if isinstance(spec, Mapping) else None
    for owner in (spec, admitted, neutral, settled):
        inputs = owner.get('inputs') if isinstance(owner, Mapping) else None
        if not isinstance(inputs, Mapping):
            continue
        for name in ('source', 'effective_settings'):
            ref = inputs.get(name)
            if object_ref(ref):
                refs[name + '_ref'] = deepcopy(
                    {key: value for key, value in ref.items()
                     if key not in {'path', 'manifest_path', 'result_path'}}
                    if isinstance(ref, Mapping) else ref)
    return {key: value for key, value in refs.items() if value is not None}


def _reconstruct_generation_result(result: InvocationResult) -> Any:
    generation_result_key, generation_result_type = _load_generation_result_type()
    task_refs = _generation_task_refs(result)

    if not result.ok:
        from astrid.core.generation.preflight import generation_error
        canonical = generation_error(result.error or {'code': 'generation_failed',
            'message': 'Generation failed'}, task_id=result.kernel_task_id)
        error = _sdk_exception_from_payload(result.error)
        # Retain the existing SDK exception taxonomy while exposing the same
        # generation envelope used by CLI/MCP and terminal Runtime readback.
        error.readiness = canonical.readiness
        error.task_id = canonical.task_id
        error.to_envelope = canonical.to_envelope
        for key, value in task_refs.items():
            setattr(error, key, value)
        raise error

    raw_result = result.raw_result
    if not isinstance(raw_result, Mapping):
        raise CapabilityRuntimeError("generation executor returned a non-mapping raw_result")

    managed_outputs = _managed_generation_output_rows(raw_result)
    hook_evidence = _producer_hook_evidence(result)
    payload_candidates: list[Mapping[str, Any]] = []
    task = raw_result.get("task")
    task = task if isinstance(task, Mapping) else {}
    settled = task.get("result") or raw_result.get("result")
    payload = raw_result.get("payload")
    if isinstance(payload, Mapping):
        payload_candidates.append(payload)
    if isinstance(settled, Mapping):
        payload_candidates.append(settled)
        settled_payload = settled.get("payload")
        if isinstance(settled_payload, Mapping):
            payload_candidates.append(settled_payload)
    generation_payload: Any = None
    generation_payload_found = False
    explicit_generation_payload = False
    for candidate in payload_candidates:
        if generation_result_key in candidate:
            generation_payload = candidate[generation_result_key]
            generation_payload_found = True
            explicit_generation_payload = True
            break
    if not generation_payload_found:
        for candidate in payload_candidates:
            manifest = candidate.get("manifest")
            if isinstance(manifest, Mapping):
                generation_payload = {"manifest": manifest}
                generation_payload_found = True
                break
    if not generation_payload_found and managed_outputs:
        generation_payload = {"manifest": {"outputs": managed_outputs}}
        generation_payload_found = True
    if not generation_payload_found and task_refs.get('manifest_ref'):
        generation_payload = {}
        generation_payload_found = True
    if not generation_payload_found:
        if not payload_candidates:
            raise CapabilityRuntimeError("generation executor returned a non-mapping payload")
        raise CapabilityRuntimeError(
            f"generation executor payload is missing {generation_result_key!r}"
        )
    if isinstance(generation_payload, generation_result_type):
        if (not managed_outputs and not task_refs and hook_evidence is None
                and "_producer_hook_evidence" not in (generation_payload.manifest or {})):
            return generation_payload
        generation_payload = generation_payload.to_dict()
    if not isinstance(generation_payload, Mapping):
        raise CapabilityRuntimeError(
            f"generation executor payload {generation_result_key!r} must be a mapping or GenerationResult"
        )
    supplied_manifest = generation_payload.get("manifest")
    if isinstance(supplied_manifest, Mapping) and "_producer_hook_evidence" in supplied_manifest:
        if hook_evidence is None or supplied_manifest["_producer_hook_evidence"] != hook_evidence:
            raise CapabilityRuntimeError("workflow producer evidence is not authenticated by the settled result")
    if hook_evidence is not None:
        from copy import deepcopy
        generation_payload = deepcopy(dict(generation_payload))
        manifest_value = generation_payload.get("manifest")
        manifest_value = dict(manifest_value) if isinstance(manifest_value, Mapping) else {}
        manifest_value["_producer_hook_evidence"] = hook_evidence
        generation_payload["manifest"] = manifest_value
    if managed_outputs:
        generation_payload = _join_managed_generation_outputs(
            generation_payload,
            managed_outputs,
        )
    else:
        generation_payload = _normalize_generation_payload(generation_payload)
    generation_payload = {**generation_payload, **task_refs}
    if task_refs.get('manifest_ref'):
        generation_payload.update(run_dir=None, image_paths=[])
    from_dict = getattr(generation_result_type, "from_dict", None)
    if not callable(from_dict):
        raise CapabilityRuntimeError("GenerationResult.from_dict is unavailable")

    reconstructed = from_dict(dict(generation_payload))
    if not isinstance(reconstructed, generation_result_type):
        raise CapabilityRuntimeError("GenerationResult.from_dict returned an unexpected type")
    return reconstructed


def _producer_hook_evidence(result: InvocationResult) -> dict[str, Any] | None:
    """Validate opted-in workflow evidence against invocation and settled CAS authority."""
    raw_result = result.raw_result
    if not isinstance(raw_result, Mapping):
        return None
    from astrid.core.generation.workflows import validate_hook_evidence

    task = raw_result.get("task")
    task = task if isinstance(task, Mapping) else {}
    settled = task.get("result") or raw_result.get("result")
    settled = settled if isinstance(settled, Mapping) else {}
    manifests: list[Mapping[str, Any]] = []
    for candidate in (raw_result.get("payload"), settled.get("payload"), settled):
        manifest = candidate.get("manifest") if isinstance(candidate, Mapping) else None
        if isinstance(manifest, Mapping):
            manifests.append(manifest)
    declarations = [manifest["producer_hook_evidence_required"] for manifest in manifests
                    if "producer_hook_evidence_required" in manifest]
    if declarations and any(value != declarations[0] for value in declarations[1:]):
        raise CapabilityRuntimeError("settled workflow producer evidence opt-in differs across result manifests")
    declared = declarations[0] if declarations else None
    managed_rows = [manifest["managed_generation_result"] for manifest in manifests
                    if isinstance(manifest.get("managed_generation_result"), Mapping)]
    if managed_rows and any(value != managed_rows[0] for value in managed_rows[1:]):
        raise CapabilityRuntimeError("settled workflow producer result differs across result manifests")
    managed = managed_rows[0] if managed_rows else None
    if not isinstance(managed, Mapping):
        if declared:
            raise CapabilityRuntimeError("settled workflow producer evidence is unavailable")
        return None
    # The embedded envelope is content addressed, but its task identifiers must
    # also agree with the Runtime invocation that returned it.
    outer_task_id = task.get("task_id") or result.kernel_task_id
    outer_attempt_id = task.get("attempt_id") or task.get("kernel_attempt_id") or result.kernel_attempt_id
    if (not outer_task_id or not outer_attempt_id
            or managed.get("task_id") != outer_task_id
            or managed.get("attempt_id") != outer_attempt_id
            or (result.kernel_task_id and result.kernel_task_id != outer_task_id)
            or (result.kernel_attempt_id and result.kernel_attempt_id != outer_attempt_id)):
        raise CapabilityRuntimeError("settled workflow producer evidence task or attempt differs from invocation")
    evidence_root = managed.get("evidence")
    producer = evidence_root.get("producer", {}) if isinstance(evidence_root, Mapping) else {}
    producer = producer if isinstance(producer, Mapping) else {}
    required = producer.get("workflow_hook_evidence_required")
    evidence = producer.get("workflow_hook_evidence")
    if declared and declared != required:
        raise CapabilityRuntimeError("settled workflow producer evidence opt-in differs from its result manifest")
    if evidence is None:
        if required:
            raise CapabilityRuntimeError("settled workflow producer evidence is unavailable")
        return None
    if not isinstance(evidence, Mapping) or not isinstance(evidence.get("authority"), Mapping):
        raise CapabilityRuntimeError("settled workflow producer evidence failed integrity validation")
    outputs = managed.get("outputs")
    primary = next((row for row in outputs or [] if isinstance(row, Mapping) and row.get("ordinal") == 0), None)
    if primary is None:
        raise CapabilityRuntimeError("settled workflow producer evidence has no primary output authority")
    authority = {"task_id": managed.get("task_id"), "attempt_id": managed.get("attempt_id"),
                 "primary_output_sha256": primary.get("sha256")}
    association = settled.get("result_manifest")
    if not isinstance(association, Mapping):
        rows = raw_result.get("managed_outputs") or settled.get("outputs") or []
        association = next((row for row in rows if isinstance(row, Mapping)
                            and row.get("output_port") == "result_manifest"), None)
    if not isinstance(association, Mapping):
        raise CapabilityRuntimeError("settled workflow producer evidence has no authenticated result manifest")
    expected = association.get("object_id") or association.get("digest")
    expected_digest = str(expected).removeprefix("sha256:")
    # An inline result association may not replace an independently retained
    # Runtime output association or manifest reference for this invocation.
    for rows in (raw_result.get("managed_outputs"), result.outputs.get("managed_outputs"), settled.get("outputs")):
        for row in rows or []:
            if (isinstance(row, Mapping) and row.get("output_port") == "result_manifest"
                    and row.get("task_id") in (None, outer_task_id)
                    and row.get("attempt_id") in (None, outer_attempt_id)):
                row_digest = row.get("object_id") or row.get("digest") or row.get("content_hash")
                if str(row_digest).removeprefix("sha256:") != expected_digest:
                    raise CapabilityRuntimeError("settled workflow producer manifest associations disagree")
    manifest_ref = _generation_task_refs(result).get("manifest_ref")
    if manifest_ref and str(manifest_ref).removeprefix("sha256:") != expected_digest:
        raise CapabilityRuntimeError("settled workflow producer manifest reference differs from association")
    settled_outputs = raw_result.get("managed_outputs") or result.outputs.get("managed_outputs") or settled.get("outputs") or []
    primary_association = next((row for row in settled_outputs if isinstance(row, Mapping)
                                and row.get("role") not in {"log", "thumbnail"}
                                and row.get("output_port") != "result_manifest"
                                and (row.get("is_primary") is True or row.get("ordinal") == 0)
                                and (row.get("sha256") or str(row.get("digest") or row.get("content_hash") or "").removeprefix("sha256:"))
                                    == primary.get("sha256")), None)
    if primary_association is None:
        raise CapabilityRuntimeError("settled workflow producer evidence primary output is not associated")
    for row in (association, primary_association):
        row_task = row.get("task_id")
        row_attempt = row.get("attempt_id")
        if ((row_task is not None and row_task != outer_task_id)
                or (row_attempt is not None and row_attempt != outer_attempt_id)):
            raise CapabilityRuntimeError("settled workflow producer output association differs from invocation")
    try:
        digest = hashlib.sha256(json.dumps(managed, sort_keys=True, separators=(",", ":"),
                                          ensure_ascii=False).encode("utf-8")).hexdigest()
        contract_row = required if isinstance(required, Mapping) else {}
        if (not contract_row.get("capability") or type(contract_row.get("max_bytes")) is not int):
            raise ValueError("workflow producer evidence opt-in is malformed")
        contract = validate_hook_evidence(evidence, capability=contract_row["capability"],
                                          max_bytes=contract_row["max_bytes"], authority=authority)
    except (TypeError, ValueError, AttributeError) as exc:
        raise CapabilityRuntimeError("settled workflow producer evidence failed integrity validation") from exc
    if digest != expected_digest or (required and required.get("capability") != contract["capability"]):
        raise CapabilityRuntimeError("settled workflow producer evidence differs from its authenticated result")
    return contract
