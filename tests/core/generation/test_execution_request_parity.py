"""RS1.10 — the Runtime's data resolver and the Agent's full path agree on ``execution_request``.

Plan 55 (§7, from the RS1 check) resolves the *thin* request — which workflow,
which values — inside the Runtime from the descriptors the host registered, and
keeps the Agent's own full path as the second resolver.  RS1.10 pins the
obligation that for **every supported entry** the two resolvers return the same
``execution_request``: the same fields, the same defaults and the same refusals.

The two resolvers compared here are the ones both producers really use:

* **Runtime — the data resolver.** ``runtime_protocol.store._normalize_execution_request``
  is what ``RealmStore.create_task`` calls on a caller's ``execution_request``,
  with the task spec's ordered ``input_object_ids`` as the CAS mirror; a refusal
  is a ``runtime_protocol.errors.ValidationError``.  The durable half of the
  obligation is also exercised through the real Runtime admission
  (``RuntimeService.create_task``) and its task read-back, so the resolver
  compared here is the one production admission runs.
* **Agent — the full path.** ``astrid.sdk.execution_request.normalize_execution_request``
  followed by ``merge_execution_input_manifest`` is what ``astrid.sdk.invocation``
  runs for every caller (SDK, command line, tool server, pack) before admission;
  a refusal is an ``ExecutionRequestError``.

Supported entries are enumerated, never hard-coded: every entry and mode the
canonical catalog (``astrid/core/model_catalog/models.yaml``) declares, with the
``supports``/``requires`` and target kinds the two resolvers support.  A test
asserts the enumeration equals the catalog's own declaration, so it cannot
silently shrink.

Scope of the agreement: the Runtime owns the scheduler-facing portion (target
identity, the ordered CAS mirror, caller-supplied binding material, remote
activation) and deliberately treats creative fields as opaque, so the Agent's
caller contract is the stricter of the two (it also refuses unknown creative
fields, non-``keep_warm`` lifecycle options, unsafe filenames and a
``schema_version`` other than 1).  This module asserts the shared surface in
both directions — everything the Agent's full path produces for a supported
entry is resolved to the same value by the Runtime, and every refusal both
sides own is produced by both, naming the same field — so a drift on either
side fails.
"""

from __future__ import annotations

import hashlib
import json
import socket
from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

import pytest

from astrid.core.generation.entries import _input_type
from astrid.core.model_catalog.registry import ModelRegistry, _load_yaml
from astrid.core.pack.loader import packs_root
from astrid.sdk.execution_request import (
    ExecutionRequestError,
    execution_request_input_manifest,
    merge_execution_input_manifest,
    normalize_execution_request,
)
from runtime_protocol.errors import ValidationError

# The Runtime's own data resolver, reached exactly as ``runtime_protocol.service``
# reaches it (the Runtime exports it to its service layer under this name).
from runtime_protocol.store import _normalize_execution_request as runtime_resolve_request


_MODELS_YAML = (
    Path(__file__).resolve().parents[3]
    / "astrid" / "core" / "model_catalog" / "models.yaml"
)

#: The capability every generation is admitted under.
_CAPABILITY = "vibecomfy.run"

#: Identities for the supported target kinds, taken from the repository's own
#: declarations: the local machine the host registers itself as, the profile
#: identity the SDK's request fixtures use, and a well-formed RunPod claim.
_PROFILE_ID = "h3-cu130"
_POD_ID = "pod-55-rs110"
_ACCOUNT_REF = "acct-55-rs110"
_VOLUME_ID = "vol-55-rs110"

#: Port types the generation pack declares for an input that Astrid manages as an
#: object (``astrid/packs/generation/pack.yaml`` via ``entries._input_type``).
_MANAGED_PORT_TYPES = frozenset({"file", "file_map"})


def supported_targets() -> dict[str, dict[str, Any]]:
    """One request target per kind both resolvers support, with canonical identities."""
    return {
        "default": {"kind": "default"},
        "machine": {"kind": "machine", "id": socket.gethostname()},
        "profile": {"kind": "profile", "profile_alias": _PROFILE_ID},
        "runpod": {
            "kind": "runpod",
            "pod_id": _POD_ID,
            "provider_account_ref": _ACCOUNT_REF,
            "storage": {"network_volume_id": _VOLUME_ID},
            "mounts": [{"source": _VOLUME_ID, "target": "/workspace"}],
        },
    }


@lru_cache(maxsize=1)
def _registry() -> ModelRegistry:
    return ModelRegistry.load_default()


def supported_entries() -> list[tuple[str, str]]:
    """Every ``(entry, mode)`` the canonical catalog declares, in sorted order."""
    return sorted(
        (model.id, mode)
        for model in _registry().list_all()
        for mode in model.modes
    )


def _mode_spec(entry_id: str, mode: str) -> Any:
    return _registry().get(entry_id).modes[mode]


@lru_cache(maxsize=1)
def _declared_port_types() -> dict[str, frozenset[str]]:
    """Every input name the generation pack declares, with its normalized types."""
    declaration = _load_yaml(packs_root() / "generation" / "pack.yaml")
    types: dict[str, set[str]] = defaultdict(set)
    for action in declaration["actions"].values():
        for port in action.get("inputs", []):
            types[str(port["name"])].add(_input_type(port.get("type")))
    return {name: frozenset(values) for name, values in types.items()}


def managed_input_names(entry_id: str, mode: str) -> list[str]:
    """The entry's required inputs Astrid carries as managed objects.

    An entry's declared ``requires`` names its bindings; the generation pack
    decides which of them name a file, and those are the ones a request carries
    as managed-input descriptors (creative scalars stay in the capability spec).
    """
    declared = _declared_port_types()
    return [
        name
        for name in _mode_spec(entry_id, mode).requires
        if declared.get(name, frozenset()) & _MANAGED_PORT_TYPES
    ]


def _object_id(entry_id: str, mode: str, name: str) -> str:
    """A CAS-shaped managed identity; neither resolver reads the object itself."""
    digest = hashlib.sha256(f"{entry_id}:{mode}:{name}".encode("utf-8")).hexdigest()
    return f"sha256:{digest}"


def _descriptor(entry_id: str, mode: str, name: str) -> dict[str, Any]:
    object_id = _object_id(entry_id, mode, name)
    return {
        "name": name,
        "object_id": object_id,
        "filename": f"{name}.bin",
        "required": True,
        "digest": object_id,
    }


def _contract_digest(entry_id: str, mode: str) -> str:
    """The entry's declared workflow identity.

    A local route declares the digest of its pinned template; other routes
    declare none, so the digest of the entry's declared route identity is used
    instead.  The request must carry a stable digest and neither resolver may
    invent or drop it.
    """
    for backend in _mode_spec(entry_id, mode).backends.values():
        declared = str(getattr(backend, "template_hash", "") or "")
        if declared:
            return declared
    return "sha256:" + hashlib.sha256(f"{entry_id}:{mode}".encode("utf-8")).hexdigest()


def _declared_request(entry_id: str, mode: str, target: Mapping[str, Any]) -> dict[str, Any]:
    """The request the Agent's full path admits for one entry and one target."""
    bindings = managed_input_names(entry_id, mode)
    return {
        "schema_version": 1,
        "target": dict(target),
        "workflow": {
            "id": entry_id,
            "contract_digest": _contract_digest(entry_id, mode),
            "required_bindings": list(bindings),
        },
        "inputs": [_descriptor(entry_id, mode, name) for name in bindings],
    }


def requests_for(entry_id: str, mode: str) -> dict[str, dict[str, Any]]:
    """Every request shape the Agent's full path admits for one supported entry."""
    shapes: dict[str, dict[str, Any]] = {}
    for kind, target in supported_targets().items():
        shapes[f"{kind}:minimal"] = {"target": dict(target)}
        shapes[f"{kind}:declared"] = _declared_request(entry_id, mode, target)
        full = _declared_request(entry_id, mode, target)
        full["retry_policy"] = {"max_attempts": 1}
        full["checks"] = {"preflight": ["source"], "outputs": ["image"]}
        full["limits"] = {"max_queue_seconds": 60, "max_runtime_seconds": 1800}
        if kind == "runpod":
            # The Agent's own prepared-RunPod defaults (``packs/runpod/prepared_task.py``).
            full["lifecycle"] = {"mode": "leave_running"}
            full["remote_activation_required"] = True
        else:
            full["lifecycle"] = {"mode": "keep_warm", "idle_timeout_seconds": 600}
        shapes[f"{kind}:full"] = full
    return shapes


def agent_resolve(request: Any) -> dict[str, Any]:
    """The Agent's full-path resolution, exactly as ``astrid.sdk.invocation`` runs it."""
    normalized = normalize_execution_request(request)
    assert normalized is not None
    # The admission path also proves the ordered CAS mirror before it admits.
    merge_execution_input_manifest(normalized, execution_request_input_manifest(normalized))
    return normalized


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


ENTRIES = supported_entries()
ENTRY_IDS = [f"{entry}:{mode}" for entry, mode in ENTRIES]


def test_supported_entries_are_the_canonical_catalog_declaration() -> None:
    """The enumeration is the catalog itself, so no entry can drop out silently."""
    declared = {
        (str(entry["id"]), str(mode))
        for entry in _load_yaml(_MODELS_YAML)["models"]
        for mode in entry["modes"]
    }
    assert declared
    assert set(ENTRIES) == declared
    assert len(ENTRIES) == len(set(ENTRIES))
    assert set(supported_targets()) == {"default", "profile", "machine", "runpod"}


@pytest.mark.parametrize(("entry_id", "mode"), ENTRIES, ids=ENTRY_IDS)
def test_agent_full_path_request_resolves_identically_in_the_runtime(entry_id: str, mode: str) -> None:
    """Every request an entry's path admits survives the Runtime resolver unchanged."""
    for name, shape in requests_for(entry_id, mode).items():
        agent_request = agent_resolve(shape)
        manifest = execution_request_input_manifest(agent_request)

        runtime_request = runtime_resolve_request(agent_request, manifest)

        assert _canonical(runtime_request) == _canonical(agent_request), name
        # The Runtime re-resolving its own result must not move it.
        assert runtime_resolve_request(runtime_request, manifest) == runtime_request, name
        # A caller re-reading the Runtime's stored request gets the same request.
        assert agent_resolve(runtime_request) == runtime_request, name
        assert execution_request_input_manifest(runtime_request) == manifest, name


@pytest.mark.parametrize(("entry_id", "mode"), ENTRIES, ids=ENTRY_IDS)
def test_defaults_agree_on_both_sides(entry_id: str, mode: str) -> None:
    """Omitted fields stay omitted, and each default the Agent applies survives the Runtime."""
    for kind, target in supported_targets().items():
        # (a) An omitted optional block is not invented by either resolver, and
        # both resolve the target identity the same way (an alias becomes an id).
        minimal = {"target": dict(target)}
        agent_minimal = agent_resolve(minimal)
        assert agent_minimal == runtime_resolve_request(minimal, []), kind
        assert set(agent_minimal) == {"target"}, kind
        assert set(agent_minimal["target"]) == (
            {"kind", "id"} if kind == "profile" else set(target)), kind

        # (b) The Agent's defaults for a managed descriptor (`required` defaults
        # to true) are what the Runtime resolves, not a second default.
        bindings = managed_input_names(entry_id, mode)
        if bindings:
            bare = {"target": dict(target), "inputs": [
                {"name": name, "object_id": _object_id(entry_id, mode, name), "filename": f"{name}.bin"}
                for name in bindings
            ]}
            resolved = agent_resolve(bare)
            assert [item["required"] for item in resolved["inputs"]] == [True] * len(bindings)
            manifest = execution_request_input_manifest(resolved)
            assert runtime_resolve_request(resolved, manifest) == resolved

        # (c) The Agent's prepared-RunPod defaults round-trip through the Runtime.
        if kind == "runpod":
            prepared = _declared_request(entry_id, mode, target)
            prepared["lifecycle"] = {"mode": "leave_running"}
            prepared["remote_activation_required"] = True
            resolved = agent_resolve(prepared)
            assert resolved["lifecycle"] == {"mode": "leave_running"}
            assert resolved["remote_activation_required"] is True
            manifest = execution_request_input_manifest(resolved)
            assert runtime_resolve_request(resolved, manifest) == resolved


def _refusal_cases(entry_id: str, mode: str) -> dict[str, tuple[Any, list[str] | None, str, str]]:
    """Requests both resolvers must refuse, with the field each one names.

    Each case is ``(request, manifest, agent needle, runtime needle)``.  A case
    that needs managed inputs is only built for entries that declare one, so the
    table is exactly the refusals each supported entry can produce.
    """
    machine = supported_targets()["machine"]
    declared = _declared_request(entry_id, mode, machine)
    manifest = execution_request_input_manifest(agent_resolve(declared))
    bindings = managed_input_names(entry_id, mode)
    object_ids = [_object_id(entry_id, mode, name) for name in bindings]

    cases: dict[str, tuple[Any, list[str] | None, str, str]] = {
        "request-not-an-object": ([], None, "must be an object", "must be an object"),
        "execution-binding": (
            {**declared, "execution_binding": {}}, None, "execution_binding", "execution_binding"),
        "target-missing": (
            {key: value for key, value in declared.items() if key != "target"},
            None, "target", "target"),
        "target-kind-unsupported": (
            {**declared, "target": {"kind": "banana"}}, None, "kind", "kind"),
        "default-target-carries-identity": (
            {**declared, "target": {"kind": "default", "id": "somewhere"}}, None, "default", "default"),
        "profile-id-alias-conflict": (
            {**declared, "target": {"kind": "profile", "id": "a", "profile_alias": "b"}},
            None, "profile_alias", "profile_alias"),
        "machine-id-conflict": (
            {**declared, "target": {"kind": "machine", "id": "a", "machine_id": "b"}},
            None, "machine_id", "machine_id"),
        "runpod-missing-provider-account": (
            {**declared, "target": {"kind": "runpod", "pod_id": _POD_ID}},
            None, "provider_account_ref", "provider_account_ref"),
        "runpod-ambiguous-id": (
            {**declared, "target": {"kind": "runpod", "id": _POD_ID, "provider_account_ref": _ACCOUNT_REF}},
            None, "runpod target", "runpod execution target"),
        "remote-activation-requires-runpod": (
            {**declared, "remote_activation_required": True}, None, "RunPod", "RunPod"),
        "remote-activation-not-boolean": (
            {**declared, "remote_activation_required": "yes"}, None, "boolean", "boolean"),
        "inputs-not-a-list": ({**declared, "inputs": {}}, None, "inputs", "inputs"),
        "inputs-name-missing": (
            {**declared, "inputs": [{"object_id": _object_id(entry_id, mode, "x"),
                                     "filename": "x.bin"}]},
            None, "name", "name"),
    }
    if len(bindings) >= 1:
        cases["inputs-duplicate-name"] = (
            {**declared, "inputs": [
                _descriptor(entry_id, mode, bindings[0]),
                {**_descriptor(entry_id, mode, bindings[0]), "object_id": "sha256:" + "f" * 64,
                 "digest": "sha256:" + "f" * 64},
            ]},
            None, "duplicate", "duplicate")
        cases["manifest-does-not-mirror"] = (
            declared, [*object_ids, "sha256:" + "e" * 64], "mirror", "mirror")
        cases["manifest-missing"] = (declared, object_ids[:-1], "mirror", "mirror")
    if len(bindings) >= 2:
        # Two names carrying one object: the CAS mirror is an ordered set.
        cases["inputs-duplicate-object-id"] = (
            {**declared, "inputs": [
                _descriptor(entry_id, mode, bindings[0]),
                {**_descriptor(entry_id, mode, bindings[1]), "object_id": _object_id(entry_id, mode, bindings[0]),
                 "digest": _object_id(entry_id, mode, bindings[0])},
            ]},
            None, "duplicate object ID", "duplicate object ID")
        cases["manifest-order"] = (
            declared, list(reversed(object_ids)), "order", "order")
    return cases


#: The refusal surface this module must cover for every supported entry, so a
#: collapsed table cannot silently stop proving the shared refusals.
_REQUIRED_REFUSAL_CASES = frozenset({
    "request-not-an-object", "execution-binding", "target-missing",
    "target-kind-unsupported", "default-target-carries-identity",
    "profile-id-alias-conflict", "machine-id-conflict",
    "runpod-missing-provider-account", "runpod-ambiguous-id",
    "remote-activation-requires-runpod", "remote-activation-not-boolean",
    "inputs-not-a-list", "inputs-name-missing",
})


@pytest.mark.parametrize(("entry_id", "mode"), ENTRIES, ids=ENTRY_IDS)
def test_shared_refusals_agree_on_both_sides(entry_id: str, mode: str) -> None:
    """Every refusal both sides own is produced by both, naming the same field."""
    covered = set()
    for name, (request, manifest, agent_needle, runtime_needle) in _refusal_cases(entry_id, mode).items():
        covered.add(name)
        with pytest.raises(ExecutionRequestError) as refused:
            normalized = normalize_execution_request(request)
            merge_execution_input_manifest(normalized, manifest)
        assert agent_needle in str(refused.value), (name, str(refused.value))
        with pytest.raises(ValidationError) as runtime_refused:
            runtime_resolve_request(request, manifest)
        assert runtime_needle in str(runtime_refused.value), (name, str(runtime_refused.value))
    assert _REQUIRED_REFUSAL_CASES <= covered


def test_refusal_table_covers_managed_input_positions() -> None:
    """Every managed-input refusal the table can build is built for some entry."""
    covered = {name for entry_id, mode in ENTRIES for name in _refusal_cases(entry_id, mode)}
    assert {"inputs-duplicate-name", "inputs-duplicate-object-id",
            "manifest-does-not-mirror", "manifest-missing", "manifest-order"} <= covered


@pytest.fixture
def runtime_service(tmp_path: Path):
    """A real Runtime realm, with a registered capability and one project object."""
    from runtime_protocol.service import RuntimeService
    from runtime_protocol.store import RealmStore

    realm = tmp_path / "realm"
    RealmStore.initialize(realm).close()
    service = RuntimeService(realm)
    capability_digest = "sha256:" + hashlib.sha256(_CAPABILITY.encode("utf-8")).hexdigest()
    service.register_capability({
        "capability_id": _CAPABILITY,
        "definition_digest": capability_digest,
        "required_resource_keys": [],
    })
    project = service.create_project({"slug": "parity", "name": "Parity"})
    staged = service.ingest_object(
        b"managed input for the RS1.10 parity proof",
        media_type="application/octet-stream",
        original_name="image_ref.bin",
        idempotency_key="rs110-input",
    )
    object_id = staged["data"]["object_id"]
    service.store.add_object_ref(project["id"], object_id.removeprefix("sha256:"))
    return service, capability_digest, project["id"], object_id


@pytest.mark.parametrize("kind", sorted(supported_targets()), ids=sorted(supported_targets()))
def test_real_runtime_admission_stores_the_agent_request_unchanged(kind: str, runtime_service) -> None:
    """The Runtime's production admission resolves and stores the Agent's request as-is."""
    service, capability_digest, project_id, object_id = runtime_service
    entry_id, mode = "qwen-image-2.1-turbo-edit", "edit"
    request = _declared_request(entry_id, mode, supported_targets()[kind])
    request["inputs"] = [{
        "name": "image_ref", "object_id": object_id, "filename": "image_ref.bin",
        "required": True, "digest": object_id,
    }]
    agent_request = agent_resolve(request)
    manifest = execution_request_input_manifest(agent_request)

    admitted = service.create_task({
        "capability_id": _CAPABILITY,
        "capability_digest": capability_digest,
        "input_object_ids": manifest,
        "spec": {"params": {"source": "rs110-parity"}},
        "execution_request": agent_request,
        "project": project_id,
        "idempotency_key": f"rs110-{kind}",
    })

    assert service.task(admitted["task"]["id"])["task"]["execution_request"] == agent_request
    assert runtime_resolve_request(agent_request, manifest) == agent_request

    # The mirror the Runtime enforces is the mirror the Agent's path derives.
    unruly = [object_id, "sha256:" + "e" * 64]
    with pytest.raises(ValidationError) as refused:
        service.create_task({
            "capability_id": _CAPABILITY,
            "capability_digest": capability_digest,
            "input_object_ids": unruly,
            "spec": {"params": {"source": "rs110-parity"}},
            "execution_request": agent_request,
            "project": project_id,
            "idempotency_key": f"rs110-{kind}-mirror",
        })
    assert "mirror" in str(refused.value)
    with pytest.raises(ExecutionRequestError) as agent_refused:
        merge_execution_input_manifest(agent_request, unruly)
    assert "mirror" in str(agent_refused.value)
