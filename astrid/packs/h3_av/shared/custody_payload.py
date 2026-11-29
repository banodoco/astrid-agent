"""Isolated definition of H3's proposed admission commitment document.

This module does not admit a build, load worker state, or establish authority.
The caller must project actual byte identities and associations into these
sections at controller admission and independently reconstruct them on reload.
No lifecycle consumes this definition until the generic seam is authorized.
"""
from __future__ import annotations

import hashlib
import json
import math
from typing import Any, Mapping, TypedDict


class CustodyPayload(TypedDict):
    version: int
    public_request: dict[str, Any]
    request_relationship: dict[str, Any]
    resolved_job: dict[str, Any]
    contribution_snapshot: dict[str, Any]
    compilation: dict[str, Any]
    workflow_members: dict[str, Any]
    workflow_inputs: dict[str, Any]
    permission_assets: list[dict[str, Any]]
    mask_schedule: dict[str, Any]
    reference_identities: list[dict[str, Any]]
    resource_estimate: dict[str, Any]


# Locators are projected to byte identities before canonicalization. In
# particular a permission row needs its digest AND grant/occurrence/selector
# association, not only a digest set. Workflow member rows bind role to digest;
# workflow inputs replace media locators with those same content identities.
# request_relationship names original/prepared identity and conform transform,
# plus explicit parent commitment and child identity for retained ordered plans.
# Task and attempt identity are host authority, not part of this admission
# digest: a retry uses the same admission and a distinct host attempt.
_SECTIONS = frozenset(CustodyPayload.__annotations__)
_LOCATOR_KEYS = frozenset({"path", "local_path", "job_dir", "build_dir", "out_dir", "bundle"})


def canonical_bytes(document: Mapping[str, Any]) -> bytes:
    """Encode the complete version-one document without silently dropping fields.

    This is a serialization definition, not a projection of mutable state.
    Reject known locator fields rather than hashing a machine-specific path or
    stripping a field that might carry meaning. Projection must preserve every
    semantic field and bind file locators through authenticated byte identities.
    """
    if set(document) != _SECTIONS or type(document.get("version")) is not int or document["version"] != 1:
        raise ValueError("H3 custody payload requires exactly the version-one sections")
    for name in _SECTIONS - {"version", "permission_assets", "reference_identities"}:
        if not isinstance(document[name], Mapping):
            raise ValueError(f"H3 custody section {name} must be an object")
    for name in ("permission_assets", "reference_identities"):
        if not isinstance(document[name], list) or any(not isinstance(row, Mapping) for row in document[name]):
            raise ValueError(f"H3 custody section {name} must be an object list")

    def check(value: Any) -> None:
        if isinstance(value, Mapping):
            if any(not isinstance(key, str) for key in value):
                raise ValueError("H3 custody keys must be strings")
            if _LOCATOR_KEYS.intersection(value):
                raise ValueError("H3 custody payload contains an unprojected locator")
            for item in value.values():
                check(item)
        elif isinstance(value, list):
            for item in value:
                check(item)
        elif value is None or type(value) in (str, bool, int):
            return
        elif type(value) is float and math.isfinite(value):
            return
        else:
            raise ValueError("H3 custody payload must contain finite JSON values")

    check(document)
    return json.dumps(document, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False).encode("utf-8")


def payload_digest(document: Mapping[str, Any]) -> str:
    """Return the opaque digest the host will retain independently of scratch."""
    return "sha256:" + hashlib.sha256(canonical_bytes(document)).hexdigest()
