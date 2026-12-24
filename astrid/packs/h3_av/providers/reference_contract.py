"""Host-neutral provider occurrence contract for the H3 audiovisual pack.

Plan 149 *Composable signals and modulation* names this module in MOD-2 and
implements it in MOD-5; the MOD-1 dependency ledger records it as row **D7**
(the Steerable-Motion pack ships one, astrid-agent has none). It resolves a
pack's advertised control operations from the pack **descriptors** themselves —
each provider's ``occurrences`` declarations — instead of a single hard-coded
``reference.strength@1``, and it admits a ``projection``-sourced input binding.

Three properties make it host-neutral:

* :data:`HOST_OPERATIONS` is **empty**. The astrid-agent host publishes no
  operation of its own, so every ``operation@version`` resolves from the
  descriptors the caller hands in. A host that does publish one declares it
  there, and a pack declaration must then match it rather than redefine it.
* A **non-media target** (for example a camera-rig orbit) omits
  ``occurrence.components``. The components list is required only when an
  operation is compiled per media port, so its absence is admitted.
* The module imports nothing from Astrid: ``h3_av`` runs where Astrid is not
  importable (``tests/packs/h3_av/test_no_astrid_imports.py``). The frozen SDK
  vocabulary it mirrors — :mod:`astrid.sdk.signals` and
  :mod:`astrid.sdk.resource_contract` — is therefore pinned by a parity test
  rather than by an import, so the two cannot silently drift.

Every refusal carries a stable, named code on :class:`ReferenceContractError`.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any

import jsonschema

__all__ = [
    "COMPONENTS",
    "DECLARATION_FIELDS",
    "HOST_OPERATIONS",
    "LOWERING_PRESETS",
    "OPERATIONS_FIELD",
    "PROJECTION_FIELDS",
    "PROJECTION_OUTPUTS",
    "ReferenceContractError",
    "admit_projection_binding",
    "digest_of",
    "mismatched_projection_port",
    "operation_index",
    "refusal",
    "require_static_target",
    "resolve_operation",
    "validate_occurrence_declaration",
    "validate_provider_occurrences",
]

# ---------------------------------------------------------------------------
# The declared-descriptor vocabulary
# ---------------------------------------------------------------------------

OPERATIONS_FIELD = "occurrences"
"""The provider-descriptor field carrying its occurrence declarations."""

#: Components a compiled port can carry. ``soundtrack`` is the audio paired to a
#: video reference, addressed independently of its video.
COMPONENTS: tuple[str, ...] = ("image", "video", "audio", "soundtrack")

#: The lowering presets a projection may declare — the pack's preset vocabulary,
#: mirrored from :data:`astrid.sdk.signals.LOWERING_PRESETS`.
LOWERING_PRESETS: tuple[str, ...] = (
    "scalar_per_frame",
    "scalar_per_group",
    "constant_only",
    "events_per_frame",
    "custom",
)

#: The representation a projection's preset lowers into: a plain scalar, a
#: string, or a typed asset (the asset's wire type is given by ``asset_type``).
PROJECTION_OUTPUTS: tuple[str, ...] = ("scalar", "string", "asset")

DECLARATION_FIELDS = frozenset(
    {"operation", "version", "kind", "components", "schema", "default", "caption"})
PROJECTION_FIELDS = frozenset({"signal", "follow", "pinned", "preset", "output", "asset_type"})

_QUALIFIED = re.compile(r"^[a-z][a-z0-9_-]*\.[a-z][a-z0-9_-]*$")
_PINNED = re.compile(r"^[0-9a-f]{64}$")
_ASSET_TYPE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")

# ---------------------------------------------------------------------------
# Refusal codes — stable, named, and (where the frozen SDK already names one)
# equal to the SDK's code of the same meaning.
# ---------------------------------------------------------------------------

UNQUALIFIED_OWNER = "unqualified_owner"
MALFORMED_DECLARATION = "malformed_occurrence_declaration"
UNKNOWN_DECLARATION_FIELD = "unknown_occurrence_field"
MISSING_DECLARATION_FIELD = "missing_occurrence_field"
UNQUALIFIED_OPERATION = "unqualified_operation"
NON_POSITIVE_VERSION = "non_positive_operation_version"
UNOWNED_KIND = "unowned_occurrence_kind"
INVALID_COMPONENTS = "invalid_occurrence_components"
INVALID_SCHEMA = "invalid_occurrence_schema"
EXTERNAL_SCHEMA_REFERENCE = "external_schema_reference"
DEFAULT_SCHEMA_MISMATCH = "occurrence_default_schema_mismatch"
INVALID_CAPTION = "invalid_occurrence_caption"
DUPLICATE_OCCURRENCE = "duplicate_occurrence"
UNDECLARED_KIND = "undeclared_occurrence_kind"
HOST_OPERATION_MISMATCH = "host_operation_mismatch"
EQUIVALENCE_MISMATCH = "operation_equivalence_mismatch"
UNKNOWN_OPERATION = "unknown_operation"
MALFORMED_BINDING = "malformed_input_binding"
MISSING_PRIMARY_REFERENCE = "missing_primary_reference"
UNKNOWN_PROJECTION_OUTPUT = "unknown_projection_output"
MISSING_ASSET_TYPE = "missing_asset_type"
UNEXPECTED_ASSET_TYPE = "unexpected_asset_type"
MISMATCHED_PROJECTION_PORT = "mismatched_projection_port"

#: Mirrored from the frozen SDK so the two cannot drift (proved by parity test).
POSITIONAL_OCCURRENCE_ID = "positional_occurrence_id"
UNKNOWN_LOWERING_PRESET = "unknown_lowering_preset"
DYNAMIC_BINDING_ON_SCALAR = "dynamic_binding_on_scalar"


class ReferenceContractError(ValueError):
    """A refused occurrence declaration, operation resolution or input binding.

    ``code`` is a stable identifier and ``remedy`` is one concrete fix, so a
    caller never has to re-derive either from the message.
    """

    def __init__(self, code: str, detail: str, *, remedy: str | None = None) -> None:
        self.code = code
        self.detail = detail
        self.remedy = remedy
        text = detail if remedy is None else f"{detail} — {remedy}"
        super().__init__(f"{code}: {text}")


def refusal(code: str, detail: str, remedy: str) -> dict[str, str]:
    """The refusal as data, in the frozen SDK shape (``status``/``code``/…)."""
    return {"status": "refused", "code": code, "detail": detail, "remedy": remedy}


def _refuse(code: str, detail: str, remedy: str) -> None:
    raise ReferenceContractError(code, detail, remedy=remedy)


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def digest_of(value: Any) -> str:
    """Registry-style 12-hex identity for admitted implementation data."""
    return hashlib.sha256(_canonical(value)).hexdigest()[:12]


def _plain(value: Any) -> Any:
    """Detach frozen or shared mappings into plain JSON data."""
    if hasattr(value, "as_dict"):
        return _plain(value.as_dict())
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted(_plain(item) for item in value)
    return value


def _document(snapshot: Any) -> Mapping[str, Any]:
    if hasattr(snapshot, "as_dict"):
        snapshot = snapshot.as_dict()
    if not isinstance(snapshot, Mapping):
        _refuse(MALFORMED_DECLARATION, "provider document must be a mapping",
                "pass the admitted snapshot or its plain mapping")
    return snapshot


def _assert_local_schema(value: Any, owner: str) -> None:
    """A declaration must never make validation retrieve an external schema."""
    if isinstance(value, Mapping):
        reference = value.get("$ref")
        if isinstance(reference, str) and not reference.startswith("#"):
            _refuse(EXTERNAL_SCHEMA_REFERENCE,
                    f"{owner}: occurrence schema reference {reference!r} is not inside the manifest",
                    "keep every $ref local to the declaring document")
        for child in value.values():
            _assert_local_schema(child, owner)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _assert_local_schema(child, owner)


# ---------------------------------------------------------------------------
# Occurrence declarations — components is optional for a non-media target
# ---------------------------------------------------------------------------


def _validate_components(owner: str, components: Any) -> tuple[str, ...]:
    if (not isinstance(components, (list, tuple)) or not components
            or len(set(components)) != len(components)
            or any(component not in COMPONENTS for component in components)):
        _refuse(INVALID_COMPONENTS,
                f"{owner}: components must be a nonempty unique subset of {list(COMPONENTS)}",
                "name each media port once, or omit components for a non-media target")
    return tuple(components)


def validate_occurrence_declaration(owner: str, declaration: Any) -> dict[str, Any]:
    """Validate one occurrence declaration and return its normalized form.

    Required: ``operation``, ``version``, ``kind`` and ``schema``. ``components``
    is **optional** — a non-media target such as ``camrig.orbit@1`` omits it —
    and, when present, must be a nonempty unique subset of :data:`COMPONENTS`.
    ``default`` and ``caption`` are optional.
    """
    if not isinstance(owner, str) or not _QUALIFIED.fullmatch(owner):
        _refuse(UNQUALIFIED_OWNER,
                f"occurrence owner {owner!r} is not a qualified pack provider id",
                "name the owner as <pack>.<provider>")
    if not isinstance(declaration, Mapping):
        _refuse(MALFORMED_DECLARATION, f"{owner}: occurrence declaration must be an object",
                "declare the occurrence as an object")
    declaration = _plain(declaration)
    unknown = sorted(set(declaration) - DECLARATION_FIELDS)
    if unknown:
        _refuse(UNKNOWN_DECLARATION_FIELD,
                f"{owner}: occurrence declaration has unknown fields {unknown}",
                f"use only {sorted(DECLARATION_FIELDS)}")
    missing = sorted({"operation", "version", "kind", "schema"} - set(declaration))
    if missing:
        _refuse(MISSING_DECLARATION_FIELD, f"{owner}: occurrence declaration is missing {missing}",
                "declare every required field")
    pack = owner.split(".", 1)[0]

    operation = declaration["operation"]
    if not isinstance(operation, str) or not _QUALIFIED.fullmatch(operation):
        _refuse(UNQUALIFIED_OPERATION, f"{owner}: operation must be a qualified name",
                "name the operation as <namespace>.<name>")

    version = declaration["version"]
    if type(version) is not int or version < 1:
        _refuse(NON_POSITIVE_VERSION, f"{owner}: version must be a positive integer",
                "use a version of 1 or greater")

    kind = declaration["kind"]
    if (not isinstance(kind, str) or not _QUALIFIED.fullmatch(kind)
            or kind.split(".", 1)[0] != pack):
        _refuse(UNOWNED_KIND, f"{owner}: kind {kind!r} must be a qualified name owned by pack {pack}",
                f"namespace the kind under {pack}")

    result: dict[str, Any] = {"operation": operation, "version": version, "kind": kind}
    if "components" in declaration:
        result["components"] = _validate_components(owner, declaration["components"])

    schema = declaration["schema"]
    if not isinstance(schema, Mapping):
        _refuse(INVALID_SCHEMA, f"{owner}: occurrence schema must be an object",
                "declare the value contract as a JSON Schema object")
    _assert_local_schema(schema, owner)
    schema = json.loads(json.dumps(schema))
    try:
        jsonschema.Draft202012Validator.check_schema(schema)
    except jsonschema.SchemaError as exc:
        _refuse(INVALID_SCHEMA, f"{owner}: occurrence schema is not a valid JSON Schema: {exc.message}",
                "fix the declared schema")
    result["schema"] = schema

    if "default" in declaration:
        try:
            jsonschema.Draft202012Validator(schema).validate(_plain(declaration["default"]))
        except jsonschema.ValidationError as exc:
            _refuse(DEFAULT_SCHEMA_MISMATCH,
                    f"{owner}: occurrence default does not match its schema: {exc.message}",
                    "author a default inside the declared value contract")
        result["default"] = _plain(declaration["default"])
    if "caption" in declaration:
        caption = declaration["caption"]
        if not isinstance(caption, str) or not caption.strip():
            _refuse(INVALID_CAPTION, f"{owner}: caption must be a nonempty string",
                    "give a caption or omit it")
        result["caption"] = caption
    return result


def validate_provider_occurrences(owner: str, fields: Mapping[str, Any]) -> tuple[dict[str, Any], ...]:
    """Validate every occurrence a provider declares; each must name its kind.

    A provider declares no ``occurrences`` by default, so a descriptor that
    supplies none is admitted with an empty tuple.
    """
    if not isinstance(fields, Mapping):
        _refuse(MALFORMED_DECLARATION, f"{owner}: provider fields must be an object",
                "pass the descriptor's fields mapping")
    declared = fields.get(OPERATIONS_FIELD, ())
    if not isinstance(declared, (list, tuple)):
        _refuse(MALFORMED_DECLARATION, f"{owner}: occurrences must be an array",
                "declare occurrences as a list")
    capabilities = fields.get("capabilities") or {}
    validated: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for declaration in declared:
        row = validate_occurrence_declaration(owner, declaration)
        identity = (row["operation"], row["version"])
        if identity in seen:
            _refuse(DUPLICATE_OCCURRENCE,
                    f'{owner}: duplicate occurrence {row["operation"]}@{row["version"]}',
                    "declare each operation@version once per provider")
        seen.add(identity)
        if row["kind"] not in capabilities:
            _refuse(UNDECLARED_KIND,
                    f'{owner}: occurrence kind {row["kind"]} is not a declared capability',
                    "contribute the kind before advertising an occurrence for it")
        validated.append(row)
    return tuple(validated)


# ---------------------------------------------------------------------------
# Resolution — every operation comes from the descriptors, not a hard-coded slot
# ---------------------------------------------------------------------------

#: Operations the host publishes itself. Astrid-agent publishes none, so every
#: operation resolves from the pack descriptors it is handed; a host that
#: publishes one adds it here and its schema and default become authoritative.
HOST_OPERATIONS: dict[str, Mapping[str, Any]] = {}


def operation_index(document: Mapping[str, Any]) -> dict[str, Any]:
    """Frozen discovery index: ``operation@version`` -> equivalent provider choices.

    An operation the host publishes keeps the host's value contract: a provider
    declaration must match it rather than define its own. Every other operation
    is admitted from its declarations, and providers of one operation must
    publish the identical value schema; a disagreement is an equivalence
    failure, not a client choice. Unused providers are still indexed, so
    discovery is independent of selection.
    """
    document = _document(document)
    capabilities = document.get("capabilities", {})
    index: dict[str, Any] = {}
    for provider in document.get("providers", ()):
        identifier = provider["id"]
        for declaration in provider["fields"].get(OPERATIONS_FIELD, ()):
            row = validate_occurrence_declaration(identifier, declaration)
            key = f"{row['operation']}@{row['version']}"
            published = HOST_OPERATIONS.get(key)
            if published is not None:
                if row["schema"] != published["schema"]:
                    _refuse(HOST_OPERATION_MISMATCH,
                            f"{identifier}: operation {key} declares a different value schema "
                            "than the host publishes",
                            "match the host-published value contract")
                if "default" in row and row["default"] != published.get("default"):
                    _refuse(HOST_OPERATION_MISMATCH,
                            f"{identifier}: operation {key} declares a different default "
                            "than the host publishes",
                            "match the host-published default")
                schema, default = published["schema"], published.get("default")
            else:
                schema, default = row["schema"], row.get("default")
            entry = index.setdefault(key, {"operation": row["operation"], "version": row["version"],
                                           "components": list(row.get("components", ())),
                                           "schema": schema, "choices": []})
            if entry["schema"] != schema:
                _refuse(EQUIVALENCE_MISMATCH,
                        f"{identifier}: operation {key} declares a different value schema "
                        "than another provider",
                        "publish the identical value schema for one operation")
            if entry["components"] != list(row.get("components", ())):
                _refuse(EQUIVALENCE_MISMATCH,
                        f"{identifier}: operation {key} declares different components "
                        "than another provider",
                        "publish the identical components for one operation")
            if default is not None:
                if entry.get("default", default) != default:
                    _refuse(EQUIVALENCE_MISMATCH,
                            f"{identifier}: operation {key} declares a different default "
                            "than another provider",
                            "publish the identical default for one operation")
                entry["default"] = default
            capability = capabilities.get(row["kind"])
            if not isinstance(capability, Mapping):
                _refuse(UNDECLARED_KIND,
                        f'{identifier}: occurrence kind {row["kind"]} is not in the admitted snapshot',
                        "admit the contributed kind before indexing its operation")
            entry["choices"].append({"provider": row["kind"], "owner": identifier,
                                     "components": list(row.get("components", ())),
                                     "digest": digest_of(_plain(capability))})
    for entry in index.values():
        entry["choices"].sort(key=lambda choice: (choice["provider"], choice["owner"]))
    return index


def resolve_operation(operations: Mapping[str, Any], operation: str, version: Any) -> Mapping[str, Any]:
    """Return one advertised operation, or refuse an operation no provider serves."""
    key = f"{operation}@{version}"
    row = operations.get(key)
    if row is None:
        _refuse(UNKNOWN_OPERATION, f"{key} is not advertised by any admitted provider",
                "contribute a provider that declares this operation, or withdraw the request")
    return row


def _is_scalar_only(row: Mapping[str, Any]) -> bool:
    """A scalar-only operation declares no media components and a numeric value."""
    return not row.get("components") and row.get("schema", {}).get("type") == "number"


def require_static_target(operation_key: str, row: Mapping[str, Any], *, is_dynamic: bool) -> dict[str, Any]:
    """A dynamic binding sent to a scalar-only operation is refused by name (T14)."""
    if is_dynamic and _is_scalar_only(row):
        _refuse(DYNAMIC_BINDING_ON_SCALAR,
                f"dynamic binding sent to the scalar-only operation {operation_key}",
                "bind a static value, or target an operation that declares a sampling spec")
    return {"status": "accepted", "operation": operation_key}


# ---------------------------------------------------------------------------
# The projection source — one primary signal reference, lowered by a preset
# ---------------------------------------------------------------------------


def admit_projection_binding(owner: str, binding: Any, *, target: Mapping[str, Any] | None = None,
                             is_dynamic: bool = False) -> dict[str, Any]:
    """Admit a ``projection``-sourced input binding.

    A projection binding is exactly ``{"projection": {...}}``. Its inner object
    names one ``signal`` and exactly one primary reference — ``follow`` (the
    occurrence it tracks, the default) or ``pinned`` (the source digest it is
    frozen to) — plus the ``preset`` that lowers it and the ``output`` the
    preset lowers into. When the caller has already resolved the operation this
    port feeds (``target``), a dynamic binding sent to a scalar-only target is
    refused by name (T14).
    """
    if not isinstance(binding, Mapping) or set(binding) != {"projection"}:
        _refuse(MALFORMED_BINDING, f"{owner}: a projection source is exactly {{'projection': {{...}}}}",
                "wrap the projection in a single 'projection' key")
    projection = binding["projection"]
    if not isinstance(projection, Mapping):
        _refuse(MALFORMED_BINDING, f"{owner}: projection must be an object",
                "declare the projection as an object")
    projection = _plain(projection)
    unknown = sorted(set(projection) - PROJECTION_FIELDS)
    if unknown:
        _refuse(MALFORMED_BINDING, f"{owner}: projection has unknown fields {unknown}",
                f"use only {sorted(PROJECTION_FIELDS)}")

    signal = projection.get("signal")
    if not isinstance(signal, str) or not signal.strip():
        _refuse(MISSING_PRIMARY_REFERENCE, f"{owner}: projection must name its signal",
                "name the signal this port is projected from")
    if ("follow" in projection) == ("pinned" in projection):
        _refuse(MISSING_PRIMARY_REFERENCE,
                f"{owner}: projection {signal} must carry exactly one primary reference, "
                "a follow or a pinned digest",
                "follow the song by default, or pin the source digest explicitly")
    if "follow" in projection:
        follow = projection["follow"]
        if not isinstance(follow, str) or not follow.strip() or follow.lstrip("+-").isdigit():
            _refuse(POSITIONAL_OCCURRENCE_ID,
                    f"{owner}: projection {signal} follows {follow!r}, which is not a durable occurrence id",
                    "name the occurrence with a durable identity, not a positional index")
    else:
        pinned = projection["pinned"]
        if not isinstance(pinned, str) or not _PINNED.fullmatch(pinned):
            _refuse(MISSING_PRIMARY_REFERENCE,
                    f"{owner}: projection {signal} is not pinned to a sha256 digest",
                    "pin the source digest as 64 lowercase hex characters")

    preset = projection.get("preset")
    if preset not in LOWERING_PRESETS:
        _refuse(UNKNOWN_LOWERING_PRESET,
                f"{owner}: projection {signal} declares unknown lowering preset {preset!r}",
                f"use one of {list(LOWERING_PRESETS)}")

    output = projection.get("output")
    if output not in PROJECTION_OUTPUTS:
        _refuse(UNKNOWN_PROJECTION_OUTPUT,
                f"{owner}: projection {signal} lowers to unknown representation {output!r}",
                f"use one of {list(PROJECTION_OUTPUTS)}")
    asset_type = projection.get("asset_type")
    if output == "asset":
        if not isinstance(asset_type, str) or not _ASSET_TYPE.fullmatch(asset_type):
            _refuse(MISSING_ASSET_TYPE,
                    f"{owner}: projection {signal} lowers to a typed asset, but declares no asset_type",
                    "name the asset's wire type, e.g. CURVE")
    elif asset_type is not None:
        _refuse(UNEXPECTED_ASSET_TYPE,
                f"{owner}: projection {signal} declares asset_type {asset_type!r} but lowers to {output}",
                "drop asset_type, or lower to an asset")

    if target is not None:
        require_static_target(f'{target["operation"]}@{target["version"]}', target, is_dynamic=is_dynamic)
    return {"status": "accepted", "binding": {"projection": projection}, "output": output}


def mismatched_projection_port(owner: str, projection: Mapping[str, Any], port_wire: str) -> dict[str, Any]:
    """A projection must lower into a representation its port's wire type carries."""
    output = projection["output"]
    if output == "scalar":
        matches = port_wire in ("FLOAT", "INT")
    elif output == "string":
        matches = port_wire == "STRING"
    else:
        matches = projection.get("asset_type") == port_wire
    if not matches:
        _refuse(MISMATCHED_PROJECTION_PORT,
                f"{owner}: a {output} projection cannot feed a {port_wire} port",
                "lower the projection into the port's declared representation")
    return {"status": "accepted", "output": output, "port": port_wire}
