"""Pack-neutral equality gate for an optional admitted build commitment.

The host must call these functions with its retained admitted spec and current
claim identity. This module performs no admission, worker I/O or publication.
A worker document is never an authority source for the expected context.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from .host_errors import HostError

#: The fields every proposal must carry, and the optional facts a machine may bind.
_REQUIRED_FIELDS = frozenset({"version", "namespace", "digest", "output_roles"})
#: ``object_info_sha256`` is the Plan 133 M9 sealed projection; Plan 146 DP-1 adds the
#: deployment's own manifest digest, the pinned image and the image build identity.
_OPTIONAL_FIELDS = frozenset({"object_info_sha256", "baked_manifest_sha256", "image_id", "build_identity"})
_SEAL = re.compile(r"^sha256:[0-9a-f]{64}$")
_BUILD_IDENTITY_FIELDS = frozenset({"base_engine_revision", "recipe", "overlay_code_digest", "gpu"})


def _validate_build_identity(value: Any) -> dict[str, str]:
    if (not isinstance(value, Mapping) or set(value) != _BUILD_IDENTITY_FIELDS
            or any(not isinstance(value[name], str) or not value[name].strip()
                   for name in _BUILD_IDENTITY_FIELDS)
            or _SEAL.fullmatch(value["overlay_code_digest"]) is None):
        raise HostError("invalid build commitment build identity")
    return {name: value[name] for name in ("base_engine_revision", "recipe", "overlay_code_digest", "gpu")}


@dataclass(frozen=True)
class BuildExecutionContext:
    namespace: str
    digest: str
    output_roles: tuple[str, ...]
    task_id: str
    attempt_id: str

    def for_role(self, role: str) -> dict[str, Any]:
        if role not in self.output_roles:
            raise HostError("build commitment output role is not admitted")
        return {"version": 1, "namespace": self.namespace, "expected_digest": self.digest,
                "task_id": self.task_id, "attempt_id": self.attempt_id, "output_role": role}


def validate_proposal(value: Any) -> dict[str, Any]:
    """Validate an opt-in proposal without assigning host execution identity."""
    if (not isinstance(value, Mapping)
            or set(value) - _OPTIONAL_FIELDS != _REQUIRED_FIELDS
            or type(value.get("version")) is not int or value["version"] != 1
            or not isinstance(value.get("namespace"), str) or not value["namespace"].strip()
            or not isinstance(value.get("digest"), str)
            or _SEAL.fullmatch(value["digest"]) is None):
        raise HostError("invalid build commitment proposal")
    for name in ("object_info_sha256", "baked_manifest_sha256"):
        seal = value.get(name)
        if seal is not None and (not isinstance(seal, str) or _SEAL.fullmatch(seal) is None):
            raise HostError(f"invalid build commitment {name}")
    image_id = value.get("image_id")
    if image_id is not None and (not isinstance(image_id, str) or not image_id.strip()):
        raise HostError("invalid build commitment image_id")
    identity = value.get("build_identity")
    roles = value.get("output_roles")
    if (not isinstance(roles, list) or not roles
            or any(not isinstance(role, str) or not role.strip() for role in roles)
            or len(roles) != len(set(roles))):
        raise HostError("build commitment output roles must be unique nonempty strings")
    validated = {"version": 1, "namespace": value["namespace"], "digest": value["digest"],
                 "output_roles": list(roles)}
    if value.get("object_info_sha256") is not None:
        validated["object_info_sha256"] = value["object_info_sha256"]
    if value.get("baked_manifest_sha256") is not None:
        validated["baked_manifest_sha256"] = value["baked_manifest_sha256"]
    if image_id is not None:
        validated["image_id"] = image_id
    if identity is not None:
        validated["build_identity"] = _validate_build_identity(identity)
    return validated


def freeze_proposal_authority(authority: Mapping[str, Any] | None,
                              proposal: Mapping[str, Any]) -> dict[str, Any]:
    """Copy a controller proposal into the existing admitted authority envelope."""
    if authority is not None and not isinstance(authority, Mapping):
        raise HostError("build commitment requires an authority object")
    frozen = dict(authority or {})
    if "build_commitment" in frozen:
        raise HostError("build commitment is reserved for the selected workflow build")
    frozen["build_commitment"] = validate_proposal(proposal)
    return frozen


def retain_context(admitted_spec: Mapping[str, Any], *, task_id: str,
                   attempt_id: str) -> BuildExecutionContext | None:
    """Bind existing immutable capability spec to the executing host claim.

    `admitted_spec` is the authority from the existing host request decoder.
    An absent commitment preserves legacy behavior. A non-object authority is invalid.
    """
    if not isinstance(admitted_spec, Mapping):
        raise HostError("build commitment requires an authority object")
    if "build_commitment" not in admitted_spec:
        return None
    proposal = validate_proposal(admitted_spec["build_commitment"])
    if any(not isinstance(value, str) or not value for value in (task_id, attempt_id)):
        raise HostError("build commitment requires current host task and attempt")
    return BuildExecutionContext(proposal["namespace"], proposal["digest"],
                                 tuple(proposal["output_roles"]), task_id, attempt_id)


def verify_output_commitments(context: BuildExecutionContext | None,
                              outputs: Sequence[Mapping[str, Any]]) -> None:
    """Check every admitted output role before the host uploads or settles.

    Outputs are the host-validated selected output descriptors. Each opts in
    with a `build_commitment` return containing computed_digest and exact host
    identity. The caller binds each descriptor's output_role independently of
    the worker's nested claim; duplicate, absent and substituted roles fail.
    """
    if context is None:
        return
    seen: set[str] = set()
    for output in outputs:
        role = output.get("output_role")
        if role not in context.output_roles or role in seen:
            raise HostError("build commitment output role is missing, duplicated or substituted")
        actual = output.get("build_commitment")
        expected = context.for_role(role)
        expected["computed_digest"] = expected.pop("expected_digest")
        if (not isinstance(actual, Mapping) or type(actual.get("version")) is not int
                or dict(actual) != expected):
            raise HostError("output build commitment differs from admitted task, attempt or role")
        seen.add(role)
    if seen != set(context.output_roles):
        raise HostError("build commitment has missing admitted output roles")


def _prepare_build_execution(context: BuildExecutionContext | None,
                             inputs: dict[str, Any]) -> dict[str, Any]:
    """Deliver a host-retained context through the existing local/machine hooks.

    The current single-hook seam executes one selected creative output. Multiple
    admitted roles require a per-role hook adapter; never silently select one.
    """
    if context is None:
        return inputs
    if len(context.output_roles) != 1:
        raise HostError("build execution context requires one admitted output role")
    if "build_execution_context" in inputs:
        raise HostError("build execution context cannot come from worker inputs")
    prepared = dict(inputs)
    execution = context.for_role(context.output_roles[0])
    prepared["build_execution_context"] = execution
    if "after_outputs_job" in prepared:
        try:
            raw = prepared["after_outputs_job"]
            job = json.loads(raw) if isinstance(raw, str) else dict(raw)
        except (ValueError, TypeError) as exc:
            raise HostError("build commitment requires a valid after_outputs job") from exc
        if not isinstance(job, dict) or "execution_context" in job:
            raise HostError("build execution context cannot come from the after_outputs job")
        job["execution_context"] = dict(execution)
        prepared["after_outputs_job"] = json.dumps(job, sort_keys=True, allow_nan=False)
    return prepared


def _verify_build_outputs(context: BuildExecutionContext | None,
                          outputs: Sequence[Mapping[str, Any]], *,
                          terminal: bool = False) -> Sequence[Mapping[str, Any]]:
    """Bind nested returns before publication, retaining logs on terminal refusal.

    A failed/cancelled producer may leave unbound creative bytes in its spool.
    Withhold that entire harvested batch while the host publishes its logs and
    original failure. The ordinary success path still raises on any mismatch.
    """
    if context is None:
        return outputs
    selected = []
    for output in outputs:
        if output.get("role", "result") != "result":
            continue
        provenance = output.get("provenance")
        selected.append({
            "output_role": f"{output.get('output_port', output.get('name'))}:{output.get('ordinal')}",
            "build_commitment": provenance.get("build_commitment") if isinstance(provenance, Mapping) else None,
        })
    try:
        verify_output_commitments(context, selected)
    except HostError:
        if terminal:
            return []
        raise
    return outputs


def bind_output_commitments(value: Any, outputs: Sequence[Mapping[str, Any]], *,
                            task_id: str, attempt_id: str | None) -> dict[str, dict[str, Any]]:
    """Copy hook returns onto actual output identities without granting authority.

    The host still compares these computed records with its independent retained
    expectation. This boundary only validates shape and the materializer's own
    task, attempt, port and ordinal, before publishing the outer provenance.
    """
    if value is None:
        return {}
    roles = [f"{output['output_port']}:{output['ordinal']}" for output in outputs]
    if (not isinstance(value, Mapping) or set(value) != set(roles) or len(set(roles)) != len(roles)
            or any(not isinstance(identity, str) or not identity for identity in (task_id, attempt_id))):
        raise HostError("build commitment does not cover the materialized output identities")
    expected_keys = {"version", "namespace", "computed_digest", "task_id", "attempt_id", "output_role"}
    bound = {}
    for role in roles:
        record = value[role]
        if (not isinstance(record, Mapping) or set(record) != expected_keys
                or record.get("task_id") != task_id or record.get("attempt_id") != attempt_id
                or record.get("output_role") != role):
            raise HostError("build commitment differs from the materialized task, attempt or output role")
        validate_proposal({"version": record["version"], "namespace": record["namespace"],
                           "digest": record["computed_digest"], "output_roles": [role]})
        bound[role] = dict(record)
    return bound
