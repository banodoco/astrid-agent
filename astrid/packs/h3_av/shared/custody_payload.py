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


def build_payload(state: Mapping[str, Any], compilation: Mapping[str, Any], *,
                  relationship: Mapping[str, Any] | None = None) -> CustodyPayload:
    """Project genuine H3 artifacts for a future trusted admission/reload gate.

    This computes a candidate document only. Its digest must be compared with
    an independently retained host expectation before composition. Recomputing
    this document from coordinated worker edits never grants new authority.
    """
    from pathlib import Path

    from .prepare import validate_resolved_job
    from .request import normalize_request

    preparation = state["preparation"]
    validate_resolved_job(preparation)
    request = normalize_request(state["request"])
    if (request.digest != state["request_digest"]
            or request.digest != preparation["intent_digest"]
            or request.value != preparation["intent"]):
        raise ValueError("H3 outer request differs from admitted original intent")
    if state["plan"].get("compilation_digest") != compilation.get("compilation_digest"):
        raise ValueError("H3 saved compilation identity differs from manifest")
    digest = compilation.get("compilation_digest")
    import re
    if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
        raise ValueError("H3 compilation identity is missing")

    def verify_file(row: Mapping[str, Any]) -> None:
        try:
            path = Path(row["path"])
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
            expected = row["sha256"].removeprefix("sha256:")
            size = row.get("size", row.get("bytes"))
            if actual != expected or size is not None and path.stat().st_size != size:
                raise ValueError("H3 committed artifact bytes differ from their identity")
        except (OSError, KeyError, TypeError, AttributeError) as exc:
            raise ValueError("H3 committed artifact is missing or malformed") from exc

    assets = preparation["assets"]
    for row in assets:
        if row.get("status") == "resolved":
            verify_file(row)
    for row in compilation["workflow"].values():
        verify_file(row)
    if "managed_assets" in compilation:
        verify_file(compilation["managed_assets"])

    # Never let a host filesystem locator determine the digest. Repository
    # member paths are semantic identities and are retained under a distinct
    # name. Absolute local paths are omitted only beside a content digest;
    # unknown locator shapes are refused instead of silently stripped.
    def project(value: Any) -> Any:
        if isinstance(value, Mapping):
            result = {}
            for key, item in value.items():
                if key == "path":
                    if not isinstance(item, str) or not isinstance(value.get("sha256"), str):
                        raise ValueError("H3 artifact locator lacks a byte identity")
                    if not Path(item).is_absolute():
                        if "member_path" in value:
                            raise ValueError("H3 artifact member path collides")
                        result["member_path"] = item
                elif key in _LOCATOR_KEYS:
                    raise ValueError("H3 payload projection encountered an unknown locator")
                else:
                    result[key] = project(item)
            return result
        if isinstance(value, (list, tuple)):
            return [project(item) for item in value]
        return value

    projected_compilation = project({key: value for key, value in compilation.items() if key != "manifest_path"})
    permission_assets = [project(row) for row in assets if str(row.get("binding", "")).startswith("permission_mask_")]
    references = [project(row) for row in assets if not str(row.get("binding", "")).startswith("permission_mask_")]
    relation = {"original_request_digest": request.digest,
                "prepared_request_digest": preparation["request_digest"],
                "source_conform": project(preparation.get("source_conform")),
                "lineage": project(dict(relationship or {}))}
    # Bind the actual composition baseline, not an unchecked saved locator.
    if state.get("source") is not None:
        source = Path(state["source"])
        relation["source_identity"] = {"sha256": hashlib.sha256(source.read_bytes()).hexdigest(),
                                       "bytes": source.stat().st_size}
    payload: CustodyPayload = {
        "version": 1, "public_request": project(request.value),
        "request_relationship": relation,
        "resolved_job": {"preparation": project(preparation), "saved_plan": project(state["plan"])},
        "contribution_snapshot": project(preparation["job"]["contribution_snapshot"]),
        "compilation": projected_compilation, "workflow_members": project(compilation["workflow"]),
        "workflow_inputs": project(compilation["workflow_inputs"]),
        "permission_assets": permission_assets, "mask_schedule": project(preparation["mask_schedule"]),
        "reference_identities": references, "resource_estimate": project(preparation["resource_estimate"]),
    }
    canonical_bytes(payload)
    return payload
