"""116-P1-B: paired generic metadata comes from the current group admission."""
from __future__ import annotations

import shutil
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from astrid.core.extensions.registry import ExtensionRegistry
from astrid.core.generation.engine_facts import comfyui_facts
from astrid.core.pack.identity import pack_digest, read_pin
from astrid.core.pack.transaction import read_group
from tests.core.pack.test_transaction import (
    Repository,
    _provider_contribution,
    _provider_point,
    accepted_refresh,
    install,
)


@pytest.fixture
def installed_provider(tmp_path, monkeypatch):
    """Publish the maintained provider fixture as an exact real Git group."""
    source = Path(__file__).resolve().parents[2] / "fixtures/h3_provider/fixture"
    repository = Repository(tmp_path / "provider-repository")
    candidate = repository.work / "packs/fixture"
    shutil.copytree(source, candidate)
    manifest_path = candidate / "pack.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["dependencies"] = {"packs": ["h3_av"]}
    manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    repository.publish()
    digest = pack_digest(candidate)
    collection = Path.home() / "Astrid/packs"
    monkeypatch.delenv("ASTRID_PACKS_PATH", raising=False)
    consent = []
    result = install(
        repository, collection, packs={"fixture": "packs/fixture"},
        expected_digests={"fixture": digest},
        consent=lambda preview: consent.append(preview) or True,
        refresh=accepted_refresh,
    )
    assert consent, "the group must pass through ordinary consent"
    assert set(result.paths) == {"fixture"}
    installed = result.paths["fixture"]
    pin = read_pin(installed / "PIN")
    assert pin["commit"] == repository.commit
    assert pin["digest"] == digest == pack_digest(installed)
    snapshot = read_group(collection)
    assert snapshot.paths["fixture"] == installed
    assert snapshot.transaction_id and snapshot.revision >= 1
    registry = ExtensionRegistry().load()
    contribution = registry.resolve("h3_av.provider", "fixture.palette")
    assert contribution.path == installed / "extensions/h3_av.provider/palette.yaml"
    assert contribution.pack == "fixture"
    return SimpleNamespace(
        root=installed, collection=collection, pin=pin, digest=digest,
        registry=registry, contribution=contribution,
    )


def _plain(value):
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_plain(item) for item in value]
    return value


def test_extension_metadata_is_exact_detached_and_captured_once(installed_provider, monkeypatch):
    from astrid.core.extensions import registry as registry_module

    registry = installed_provider.registry
    contribution = installed_provider.contribution
    expected = {
        "point": contribution.point, "api": contribution.api,
        "version": contribution.version, "digest": contribution.digest,
        "fields": _plain(contribution.fields),
    }
    checked = []
    require_current = registry._require_current

    def current(value):
        checked.append(value.id)
        return require_current(value)

    def forbidden(*_args, **_kwargs):
        pytest.fail("metadata projection imported provider code")

    monkeypatch.setattr(registry, "_require_current", current)
    monkeypatch.setattr(registry_module, "_import_ref", forbidden)
    facts = comfyui_facts(registry)
    assert checked == ["fixture.palette"]
    assert set(facts.extension_facts) == set(facts.extension_metadata) == {"fixture.palette"}
    metadata = facts.extension_metadata["fixture.palette"]
    assert _plain(metadata) == expected
    assert set(facts.extension_facts["fixture.palette"]) == {
        "pack_id", "group_identity", "action_ids", "action_outputs"}
    with pytest.raises(TypeError):
        facts.extension_metadata["fixture.palette"] = {}
    with pytest.raises(TypeError):
        metadata["api"] = 2
    with pytest.raises(TypeError):
        metadata["fields"]["intent"]["line"] = "changed"
    assert metadata["fields"]["actions"] == ("fixture.make_palette",)
    assert metadata["fields"]["footprint"]["requirements"] == ("fixture.make_palette.image",)

    # Registry records contain nested mutable YAML values. The exported snapshot
    # must not alias those values even though no provider code is imported.
    contribution.fields["intent"]["line"] = "mutated after capture"
    assert _plain(metadata) == expected


@pytest.mark.parametrize("damage", [
    "source", "definitions", "group", "disabled", "incompatible", "removed",
])
def test_extension_metadata_and_facts_refuse_the_same_unadmitted_record(
        installed_provider, monkeypatch, damage):
    from astrid.core.extensions import registry as registry_module

    registry = installed_provider.registry
    before = comfyui_facts(registry)
    assert "fixture.palette" in before.extension_metadata
    if damage == "source":
        (installed_provider.root / "uncommitted.txt").write_text("different bytes")
    elif damage == "definitions":
        (installed_provider.root / ".build/definitions.json").write_text("{}")
    elif damage == "group":
        (installed_provider.collection / ".group.json").unlink()
    elif damage == "disabled":
        monkeypatch.setattr(registry_module, "disabled_ids", lambda: frozenset({"fixture.palette"}))
    elif damage == "incompatible":
        path = installed_provider.contribution.path
        path.write_text(path.read_text().replace("api: 1", "api: 2", 1))
    else:
        installed_provider.contribution.path.unlink()
    after = comfyui_facts(registry)
    assert "fixture.palette" not in after.extension_facts
    assert "fixture.palette" not in after.extension_metadata
    assert set(after.extension_facts) == set(after.extension_metadata)
    # A previous immutable observation does not silently change underneath its hook.
    assert before.extension_metadata["fixture.palette"]["api"] == 1


def test_generic_metadata_reaches_description_and_build_with_the_same_identity(tmp_path, monkeypatch):
    from astrid.core.generation import entries, workflows

    repository = Repository(tmp_path / "generic-provider-repository")
    _provider_point(repository.work / "packs/shared")
    _provider_contribution(repository.work / "packs/alpha")
    repository.publish()
    monkeypatch.delenv("ASTRID_PACKS_PATH", raising=False)
    consent = []
    install(repository, Path.home() / "Astrid/packs", refresh=accepted_refresh,
            consent=lambda preview: consent.append(preview) or True)
    assert consent
    registry = ExtensionRegistry().load()
    contribution = registry.resolve("shared.provider", "alpha.provider")
    expected = comfyui_facts(registry)
    assert set(expected.extension_metadata) == {"alpha.provider"}
    assert expected.extension_metadata[contribution.id] == {
        "point": "shared.provider", "api": contribution.api,
        "version": contribution.version, "digest": contribution.digest, "fields": {},
    }
    observed = {}

    def capabilities(*, engine):
        observed["description"] = (engine.extension_facts, engine.extension_metadata)
        return {}

    class Captured(Exception):
        pass

    def build(inputs, files, out, *, engine, check_runtime=False):
        observed["build"] = (engine.extension_facts, engine.extension_metadata)
        raise Captured

    original = workflows.hook

    def hook(registry, contribution, name):
        return capabilities if name == "capabilities" else original(registry, contribution, name)

    monkeypatch.setattr(workflows, "hook", hook)
    entry = entries.find_entry("h3")
    assert entry is not None
    assert entries._entry_capabilities(entry) == {}
    with pytest.raises(Captured):
        entries.build_entry({**entry, "hooks": {"build": build}}, {}, tmp_path,
                            registry=registry)
    pair = (expected.extension_facts, expected.extension_metadata)
    assert observed == {"description": pair, "build": pair}

    isolated = ExtensionRegistry(roots=[], sdk_root=tmp_path / "empty-sdk",
                                 discover=lambda **_: []).load()
    with pytest.raises(Captured):
        entries.build_entry({**entry, "hooks": {"build": build}}, {}, tmp_path, registry=isolated)
    assert observed["build"] == ({}, {})
    from astrid.core.generation.engine_facts import _BUILD_REGISTRY
    assert _BUILD_REGISTRY.get() is None
