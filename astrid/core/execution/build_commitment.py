"""Pack-neutral equality gate for an optional admitted build commitment.

The host must call these functions with its retained admitted spec and current
claim identity. This module performs no admission, worker I/O or publication.
A worker document is never an authority source for the expected context.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, Mapping, Sequence

from .host_errors import HostError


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
            or set(value) != {"version", "namespace", "digest", "output_roles"}
            or type(value.get("version")) is not int or value["version"] != 1
            or not isinstance(value.get("namespace"), str) or not value["namespace"].strip()
            or not isinstance(value.get("digest"), str)
            or re.fullmatch(r"sha256:[0-9a-f]{64}", value["digest"]) is None):
        raise HostError("invalid build commitment proposal")
    roles = value.get("output_roles")
    if (not isinstance(roles, list) or not roles
            or any(not isinstance(role, str) or not role.strip() for role in roles)
            or len(roles) != len(set(roles))):
        raise HostError("build commitment output roles must be unique nonempty strings")
    return {"version": 1, "namespace": value["namespace"], "digest": value["digest"],
            "output_roles": list(roles)}


def retain_context(admitted_spec: Mapping[str, Any], *, task_id: str,
                   attempt_id: str) -> BuildExecutionContext | None:
    """Bind existing immutable capability spec to the executing host claim.

    `admitted_spec` is already unwrapped by the existing host request decoder.
    An absent field preserves legacy behavior. An explicit null is invalid.
    """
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
