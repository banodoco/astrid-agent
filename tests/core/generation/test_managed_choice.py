"""CPU proof that an explicit managed operation is one bound, previewable choice.

Selecting a managed backend binds the submit, poll and media destination
allowlist and the required credential to *that* backend, and offers only the
operations it serves. Machine flags, engine flags, a missing credential, a
changed model and an unsupported slot are each refused before the provider or
the workspace is contacted.
"""
from __future__ import annotations

import json
import types
from pathlib import Path

import pytest

_TEST_BACKEND_ID = "test27"
_TEST_CREDENTIAL = "TEST27_API_KEY"
_TEST_DESTINATION = "api.test27.example:443"


def _write_installed_v3_descriptor(root: Path) -> Path:
    """Install one new schema v3 pack: a provider action plus its backend descriptor.

    The descriptor declares the managed operation policy (provider, credential
    and the submit, poll and media destinations the operation may reach) that
    the selected backend binds.
    """
    from astrid.pack_api import VERSION as PACK_API_VERSION

    pack = root / _TEST_BACKEND_ID
    pack.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": 3,
        "id": _TEST_BACKEND_ID,
        "name": "Test 27 managed provider",
        "version": "1.0.0",
        "pack_api": "%d.%d" % PACK_API_VERSION,
        "status": "experimental",
        "domain": "integration",
        "stability": "experimental",
        "support": "community",
        "visibility": "visible",
        "description": "Managed-operation fixture pack.",
        "actions": {
            "chime": {
                "name": "Test 27 chime",
                "description": "Test 27 managed chime fixture action.",
                "inputs": [],
                "outputs": [],
                "invocation": {"kind": "command", "command": {"argv": ["{python_exec}", "-c", "print('{}')"]}},
                "isolation": {"mode": "subprocess", "network": True},
                "secrets": [_TEST_CREDENTIAL],
                "metadata": {
                    "adapter_family": "provider",
                    "api_provider": _TEST_BACKEND_ID,
                    "env": [_TEST_CREDENTIAL],
                    "network_policy": {"allowed_destinations": [_TEST_DESTINATION]},
                },
            },
        },
        "extensions": {
            "generation": {
                "backends": [
                    {
                        "id": _TEST_BACKEND_ID,
                        "module": "astrid.core.generation.backends.fal",
                        "class": "FalBackend",
                        "label": "Test 27 managed provider",
                        "operations": {
                            "provider": _TEST_BACKEND_ID,
                            "credential": _TEST_CREDENTIAL,
                            "destinations": [_TEST_DESTINATION],
                        },
                    },
                ],
            },
        },
    }
    (pack / "pack.yaml").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return root


def _installed_backends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The shipped backend registry plus the new installed v3 descriptor."""
    import astrid.core.generation.backends.registry as backend_registry_module

    pack_root = _write_installed_v3_descriptor(tmp_path / "packs")
    backends = backend_registry_module.load_default_generation_backend_registry(
        extra_pack_roots=(str(pack_root),)
    )
    monkeypatch.setattr(
        backend_registry_module, "load_default_generation_backend_registry", lambda **_kw: backends
    )
    return backends


def _registry_with_test_row(backends, *, endpoint: str = "https://api.test27.example/v1/chime"):
    """The shipped catalog plus one matching row naming the installed descriptor."""
    import yaml

    import astrid.core.model_catalog.registry as registry_module
    from astrid.core.model_catalog.registry import ModelRegistry
    from astrid.core.model_catalog.schema import validate_registry_with_backends

    yaml_path = Path(registry_module.__file__).resolve().parent / "models.yaml"
    raw = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    raw["models"].insert(
        0,
        {
            "id": "test27-chime",
            "modality": "audio",
            "modes": {
                "music": {
                    "supports": ["prompt"],
                    "requires": ["prompt"],
                    "backends": {
                        _TEST_BACKEND_ID: {
                            "endpoint": endpoint,
                            "price": {"unit": "audio", "usd": 0.5},
                        },
                    },
                },
            },
        },
    )
    entries = validate_registry_with_backends(
        raw,
        allowed_backend_ids=tuple(
            descriptor.backend_id for descriptor in backends.descriptors()
        ),
    )
    return ModelRegistry(entries)


def test_preview_lists_only_the_selected_backends_operations(tmp_path, monkeypatch):
    """Each backend previews its own operations, credential and destinations."""
    from astrid.core.generation import listing

    backends = _installed_backends(tmp_path, monkeypatch)
    registry = _registry_with_test_row(backends)

    cloud = listing.compatible_operations("cloud", registry=registry, backends=backends)
    assert {operation["execution"] for operation in cloud} == {"cloud"}
    assert {operation["credential"] for operation in cloud} == {"FAL_KEY"}
    assert all(destination.endswith(":443") for operation in cloud for destination in operation["destinations"])
    cloud_models = {operation["model"] for operation in cloud}
    assert "flux-dev" in cloud_models
    assert {"test27-chime", "minimax-music-3.0"}.isdisjoint(cloud_models)

    installed = listing.compatible_operations(_TEST_BACKEND_ID, registry=registry, backends=backends)
    assert [
        (operation["model"], operation["mode"], operation["execution"], operation["provider"],
         operation["credential"], operation["destinations"])
        for operation in installed
    ] == [
        ("test27-chime", "music", _TEST_BACKEND_ID, _TEST_BACKEND_ID, _TEST_CREDENTIAL,
         [_TEST_DESTINATION]),
    ]

    wavespeed = listing.compatible_operations("wavespeed", registry=registry, backends=backends)
    assert [(operation["model"], operation["mode"], operation["credential"],
             operation["destinations"]) for operation in wavespeed] == [
        ("minimax-music-3.0", "music", "WAVESPEED_API_KEY", ["api.wavespeed.ai:443"]),
    ]


def test_unsupported_slot_and_unmanaged_selection_are_refused(tmp_path, monkeypatch):
    """A backend only serves its own declared operations; the rest is refused by name."""
    from astrid.core.contracts.errors import AstridError
    from astrid.core.generation import listing

    backends = _installed_backends(tmp_path, monkeypatch)
    registry = _registry_with_test_row(backends)

    operation = listing.managed_operation(
        _TEST_BACKEND_ID, model="test27-chime", mode="music", registry=registry, backends=backends
    )
    assert operation["digest"].startswith("sha256:")
    assert operation["endpoint"] == "https://api.test27.example/v1/chime"
    assert operation["price"] == {"usd": 0.5, "unit": "audio"}

    changed = _registry_with_test_row(backends, endpoint="https://api.test27.example/v2/chime")
    assert listing.managed_operation(
        _TEST_BACKEND_ID, model="test27-chime", mode="music", registry=changed, backends=backends
    )["digest"] != operation["digest"]

    with pytest.raises(AstridError) as unsupported:
        listing.managed_operation(
            _TEST_BACKEND_ID, model="flux-dev", mode="t2i", registry=registry, backends=backends
        )
    assert unsupported.value.code == "managed_operation_unsupported"
    assert unsupported.value.valid_options == ("test27-chime@music",)

    with pytest.raises(AstridError) as unmanaged:
        listing.operation_backend("local", backends=backends)
    assert unmanaged.value.code == "not_a_managed_operation"
    assert _TEST_BACKEND_ID in unmanaged.value.valid_options

    with pytest.raises(AstridError) as unknown:
        listing.operation_backend("no-such-backend", backends=backends)
    assert unknown.value.code == "unknown_generation_backend"


def test_host_binds_credentials_and_routes_to_the_selected_backend():
    """The host reads one provider's credential and one provider's routes, never a sibling's."""
    from astrid.core.execution import generic_host

    record = types.SimpleNamespace(id="generation.generate_audio")
    policy = {
        "allowed_protocols": ["dns", "tcp"],
        "allowed_destinations": ["queue.fal.run:443", "fal.run:443", "api.wavespeed.ai:443"],
        "allow_redirects": False,
    }

    fal = generic_host._bind_routes_to_backend(record, policy, "cloud")
    assert fal["allowed_destinations"] == ["queue.fal.run:443", "fal.run:443"]
    assert fal["provider"] == "fal" and fal["execution"] == "cloud"
    assert policy["allowed_destinations"] == ["queue.fal.run:443", "fal.run:443", "api.wavespeed.ai:443"]

    wavespeed = generic_host._bind_routes_to_backend(record, policy, "wavespeed")
    assert wavespeed["allowed_destinations"] == ["api.wavespeed.ai:443"]
    assert wavespeed["provider"] == "wavespeed"

    with pytest.raises(generic_host.HostError) as unroutable:
        generic_host._bind_routes_to_backend(record, {"allowed_destinations": ["example.com:443"]}, "cloud")
    assert "declares no fal route for execution 'cloud'" in str(unroutable.value)

    fal_only = {"allowed_destinations": ["queue.fal.run:443"]}
    assert generic_host._bind_routes_to_backend(record, fal_only, "local") is fal_only

    assert generic_host._unbound_backend_credentials(None) == frozenset()
    assert "FAL_KEY" not in generic_host._unbound_backend_credentials("cloud")
    assert "WAVESPEED_API_KEY" in generic_host._unbound_backend_credentials("cloud")
    assert "FAL_KEY" in generic_host._unbound_backend_credentials("wavespeed")

    assert generic_host._selected_managed_backend({}) is None
    assert generic_host._selected_managed_backend({"execution": "local"}) is None
    assert generic_host._selected_managed_backend({"execution": "cloud"}) == "cloud"


def test_explicit_managed_operation_refusals_happen_before_any_contact(tmp_path, monkeypatch):
    """Preview binds the selected operation; every unserviceable request refuses first."""
    from astrid.core.contracts.errors import AstridError
    from astrid.core.util.credentials_scope import CredentialsScope
    from astrid.sdk.exceptions import CapabilityPreconditionError, CapabilityValidationError
    from astrid.sdk.generation import GenerationFacade, GenerationInputError, generate as facade

    contacts: list[tuple[str, dict]] = []

    def _invoke(self, capability_id, /, **kwargs):
        contacts.append((capability_id, kwargs))
        return {"dry_run": True, "capability": capability_id}

    monkeypatch.setattr(GenerationFacade, "_invoke", _invoke)
    monkeypatch.setattr(CredentialsScope, "get_local", classmethod(lambda cls, provider, **_kw: "test-key"))

    preview = facade.image(
        model="flux-dev", mode="t2i", execution="cloud", out=tmp_path, project="managed-proof",
        prompt="managed proof", dry_run=True,
    )
    operation = preview["operation"]
    assert (operation["model"], operation["mode"], operation["execution"], operation["provider"]) == (
        "flux-dev", "t2i", "cloud", "fal"
    )
    assert operation["credential"] == "FAL_KEY"
    assert operation["endpoint"] == "fal-ai/flux/dev"
    assert operation["digest"].startswith("sha256:")
    assert {item["model"] for item in preview["compatible_operations"]} >= {"flux-dev"}
    assert all(item["execution"] == "cloud" for item in preview["compatible_operations"])
    assert contacts and contacts[-1][1]["inputs"]["model"] == "flux-dev"

    wavespeed = facade.audio(
        model="minimax-music-3.0", mode="music", execution="wavespeed", out=tmp_path, project="managed-proof",
        prompt="managed proof", dry_run=True,
    )
    assert wavespeed["operation"]["credential"] == "WAVESPEED_API_KEY"
    assert wavespeed["operation"]["destinations"] == ["api.wavespeed.ai:443"]
    assert [item["model"] for item in wavespeed["compatible_operations"]] == ["minimax-music-3.0"]

    before = len(contacts)
    with pytest.raises(CapabilityValidationError) as engine:
        facade.image(model="flux-dev", mode="t2i", execution="cloud", engine="comfyui",
                     out=tmp_path, project="managed-proof", prompt="managed proof", dry_run=True)
    assert "an engine selects the local ComfyUI route" in str(engine.value)

    with pytest.raises(CapabilityValidationError) as machine:
        facade.image(model="flux-dev", mode="t2i", execution="cloud", placement="runpod",
                     out=tmp_path, project="managed-proof", prompt="managed proof", dry_run=True)
    assert "valid placements: omitted or 'auto'" in str(machine.value)

    with pytest.raises(GenerationInputError) as changed:
        facade.image(model="flux-dev", mode="t2i", execution="cloud", out=tmp_path, project="managed-proof",
                     prompt="managed proof", dry_run=True, expect_operation="sha256:" + "0" * 64)
    assert "changed after this preview" in str(changed.value)

    def _missing(cls, provider, **_kw):
        raise AstridError(f"no {provider} key configured", code="credentials_missing")

    monkeypatch.setattr(CredentialsScope, "get_local", classmethod(_missing))
    with pytest.raises(CapabilityPreconditionError) as uncredentialed:
        facade.image(model="flux-dev", mode="t2i", execution="cloud", out=tmp_path, project="managed-proof",
                     prompt="managed proof", dry_run=True)
    assert "FAL_KEY" in str(uncredentialed.value)
    assert "Nothing was sent" in str(uncredentialed.value)

    monkeypatch.setattr(CredentialsScope, "get_local", classmethod(lambda cls, provider, **_kw: "test-key"))
    with pytest.raises(CapabilityValidationError) as unsupported:
        facade.image(model="flux-dev", mode="t2i", execution="wavespeed", out=tmp_path, project="managed-proof",
                     prompt="managed proof", dry_run=True)
    assert "wavespeed" in str(unsupported.value)

    assert len(contacts) == before
