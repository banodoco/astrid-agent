"""116-P1-B: adapt only paired admitted host records, without provider discovery."""
from __future__ import annotations

import builtins
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.packs.h3_av.shared.contributions import (
    ProviderInputs, host_provider_inputs, thaw,
)
from tests.packs.h3_av.test_provider_snapshot_integration import _provider


def _engine():
    provider = _provider()
    return SimpleNamespace(
        extension_facts={provider.id: {
            "pack_id": "fixture", "action_ids": ("fixture.make_palette",),
            "group_identity": {"sourceDigest": "a" * 64,
                               "definitionsDigest": "b" * 64, "committedRevision": 1},
        }},
        extension_metadata={provider.id: {
            "point": "h3_av.provider", "api": provider.api,
            "version": provider.provenance["version"],
            "digest": provider.provenance["digest"], "fields": provider.fields,
        }},
    )


def test_admitted_metadata_becomes_provider_inputs_without_import_or_files(monkeypatch):
    engine = _engine()

    def forbidden(*_args, **_kwargs):
        raise AssertionError("the adapter must only read explicit host values")

    with monkeypatch.context() as patch:
        patch.setattr(builtins, "open", forbidden)
        patch.setattr(Path, "home", forbidden)
        patch.setattr(Path, "read_text", forbidden)
        patch.setattr(builtins, "__import__", forbidden)
        inputs = host_provider_inputs(engine)
    assert len(inputs.contributions) == 1
    provider = inputs.contributions[0]
    metadata = engine.extension_metadata["fixture.palette"]
    assert (provider.id, provider.api) == ("fixture.palette", metadata["api"])
    assert provider.provenance == {
        "pack": "fixture", "version": metadata["version"], "digest": metadata["digest"],
    }
    assert thaw(provider.fields) == thaw(metadata["fields"])
    assert provider.admit is None
    assert inputs.admitted_actions == ("fixture.make_palette",)
    assert inputs.selected == inputs.used_kinds == inputs.available_requirements == ()
    assert inputs.parameters == {}


def test_adapter_ignores_non_h3_points_even_with_an_h3_named_id():
    engine = _engine()
    # This row deliberately lacks every H3 field. Point filtering must precede
    # any interpretation of the record or its admitted actions.
    engine.extension_metadata["h3_av.unrelated"] = {"point": "another.provider"}
    engine.extension_facts["h3_av.unrelated"] = object()
    inputs = host_provider_inputs(engine)
    assert [provider.id for provider in inputs.contributions] == ["fixture.palette"]
    assert inputs.admitted_actions == ("fixture.make_palette",)


@pytest.mark.parametrize("missing", ["facts", "metadata", "same_key"])
def test_adapter_requires_identical_qualified_keys(missing):
    engine = _engine()
    if missing == "facts":
        engine.extension_facts.clear()
    elif missing == "metadata":
        engine.extension_metadata.clear()
    else:
        engine.extension_metadata["other.palette"] = engine.extension_metadata.pop("fixture.palette")
    assert host_provider_inputs(engine) == ProviderInputs()


@pytest.mark.parametrize("structural", [False, True])
def test_existing_injected_provider_inputs_win_over_generic_metadata(structural):
    engine = _engine()
    explicit = ProviderInputs(contributions=(_provider(),), selected=("fixture.palette",),
                              admitted_actions=("fixture.make_palette",),
                              available_requirements=("fixture.make_palette.image",),
                              parameters={"fixture.palette": {}})
    engine.extension_facts["h3_av.provider"] = (
        SimpleNamespace(**vars(explicit)) if structural else explicit)
    engine.extension_metadata = object()  # Must not be inspected for an injected value.
    assert host_provider_inputs(engine) == explicit


def test_malformed_injected_value_is_not_replaced_by_generic_metadata():
    engine = _engine()
    engine.extension_facts["h3_av.provider"] = object()
    with pytest.raises(ValueError, match="must be an explicit ProviderInputs value"):
        host_provider_inputs(engine)


def test_absent_metadata_preserves_empty_inputs():
    assert host_provider_inputs(SimpleNamespace()) == ProviderInputs()
    engine = _engine()
    del engine.extension_metadata
    assert host_provider_inputs(engine) == ProviderInputs()
