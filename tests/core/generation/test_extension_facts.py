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
from tests.core.extensions.test_installed_provider_host import (
    _host_dependency,
    installed_metadata_statuses,  # noqa: F401 - shared fixture
)
from tests.core.pack.test_transaction import (
    Repository,
    _provider_contribution,
    _provider_point,
    accepted_refresh,
    install,
)


@pytest.fixture
def installed_provider(tmp_path, monkeypatch, steerable_motion_host):
    """Publish the maintained provider fixture as an exact real Git group."""
    source = Path(__file__).resolve().parents[2] / "fixtures/h3_provider/fixture"
    repository = Repository(tmp_path / "provider-repository")
    candidate = repository.work / "packs/fixture"
    shutil.copytree(source, candidate)
    manifest_path = candidate / "pack.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["dependencies"] = {"packs": ["steerable_motion"]}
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
        refresh=accepted_refresh, **_host_dependency(steerable_motion_host),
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
    contribution = registry.resolve("steerable_motion.provider", "fixture.palette")
    assert contribution.path == installed / "extensions/steerable_motion.provider/palette.yaml"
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
        "pack_id", "group_identity", "action_ids", "action_outputs", "status"}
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


def test_generic_metadata_reaches_description_and_build_with_the_same_identity(
        tmp_path, monkeypatch, steerable_motion_host):
    from astrid.core.generation import entries, workflows

    # The stock generator is discovered before the ambient pack roots are removed for the install.
    entry = entries.find_entry("h3")
    assert entry is not None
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


def test_mixed_status_facts_are_paired_current_immutable_and_metadata_only(
        installed_metadata_statuses, monkeypatch):  # noqa: F811 - imported fixture
    from astrid.core.extensions import registry as registry_module
    from astrid.core.pack.transaction import read_group

    installed = installed_metadata_statuses
    registry = installed.registry
    checked = []
    require_current = registry._require_current

    def current(value):
        checked.append(value.id)
        return require_current(value)

    def forbidden(*_args, **_kwargs):
        pytest.fail("metadata projection imported provider code")

    monkeypatch.setattr(registry, "_require_current", current)
    monkeypatch.setattr(registry_module, "_import_ref", forbidden)
    engine = comfyui_facts(registry)
    assert checked == sorted(installed.expected)
    assert set(engine.extension_facts) == set(engine.extension_metadata) == set(installed.expected)
    admission = read_group(installed.collection).admissions["fixture"]
    for identifier, status in installed.expected.items():
        row = engine.extension_facts[identifier]
        contribution = installed.contributions[identifier]
        assert row == {
            "pack_id": "fixture", "status": status,
            "group_identity": {key: admission[key] for key in (
                "sourceDigest", "definitionsDigest", "committedRevision")},
            "action_ids": ("fixture.make_palette",),
            "action_outputs": {"fixture.make_palette": ("image",)},
        }
        assert _plain(engine.extension_metadata[identifier]) == {
            "point": contribution.point, "api": contribution.api,
            "version": contribution.version, "digest": contribution.digest,
            "fields": _plain(contribution.fields),
        }
        with pytest.raises(TypeError):
            row["status"] = "changed"
    assert engine.extension_facts["fixture.palette"] is not engine.extension_facts["fixture.palette_beta"]
    installed.contributions["fixture.palette_beta"].fields["intent"]["line"] = "after capture"
    assert engine.extension_metadata["fixture.palette_beta"]["fields"]["intent"]["line"] != "after capture"
    assert engine.extension_facts["fixture.palette_beta"]["status"] == "experimental"


@pytest.mark.parametrize("damage", [
    "source", "pin", "definitions", "group", "unadmitted", "disabled", "stale", "removed",
])
def test_mixed_status_facts_and_metadata_keep_admission_gates(
        installed_metadata_statuses, monkeypatch, damage):  # noqa: F811 - imported fixture
    import json

    from astrid.core.extensions import registry as registry_module

    installed = installed_metadata_statuses
    registry = installed.registry
    before = comfyui_facts(registry)
    assert {key: row["status"] for key, row in before.extension_facts.items()} == installed.expected
    beta = "fixture.palette_beta"
    if damage == "source":
        (installed.root / "uncommitted.txt").write_text("different source bytes")
    elif damage == "pin":
        path = installed.root / "PIN"
        value = json.loads(path.read_text())
        value["digest"] = "0" * 64
        path.write_text(json.dumps(value) + "\n")
    elif damage == "definitions":
        (installed.root / ".build/definitions.json").write_text("{}")
    elif damage == "group":
        (installed.collection / ".group.json").unlink()
    elif damage == "unadmitted":
        path = installed.collection / ".group.json"
        value = json.loads(path.read_text())
        value["admissions"].pop("fixture")
        path.write_text(json.dumps(value))
    elif damage == "disabled":
        monkeypatch.setattr(registry_module, "disabled_ids", lambda: frozenset({beta}))
    elif damage == "stale":
        # Change actual source between listing and the existing currentness check.
        contributions = registry.contributions

        def listed(point, **kwargs):
            rows = contributions(point, **kwargs)
            if any(row.id == beta for row in rows):
                path = installed.contributions[beta].path
                path.write_text(path.read_text().replace("status: experimental", "status: active"))
            return rows

        monkeypatch.setattr(registry, "contributions", listed)
    else:
        installed.contributions[beta].path.unlink()

    def forbidden(*_args, **_kwargs):
        pytest.fail("damaged metadata projection imported provider code")

    monkeypatch.setattr(registry_module, "_import_ref", forbidden)
    after = comfyui_facts(registry)
    expected = set(installed.expected) - {beta} if damage == "disabled" else set()
    assert set(after.extension_facts) == set(after.extension_metadata) == expected
    assert before.extension_facts[beta]["status"] == "experimental"
    assert before.extension_metadata[beta]["digest"] == installed.contributions[beta].digest
