"""116-P1: actual group installation must reach host projection and worker selection.

These are CPU-only boundary checks. They use the existing transaction owner and
the normal source lookups; no injected ProviderInputs or fabricated active source
can stand in for the missing installed-provider connection.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from astrid.core.extensions.registry import ExtensionRegistry
from astrid.core.pack.identity import pack_digest, read_pin
from astrid.core.pack.transaction import read_group
from tests.core.pack.test_transaction import Repository, accepted_refresh, install


def _host_dependency(collection):
    """The fixture depends on the Steerable Motion host, which is a selected root, not installed here."""
    from importlib.metadata import version

    names = ("vibecomfy", "pillow", "jsonschema", "referencing", "pyyaml")
    return {"selected_roots": (collection,), "python_packages": {name: version(name) for name in names}}


@pytest.fixture
def installed_provider(tmp_path, monkeypatch, steerable_motion_host):
    """Publish the maintained provider fixture as an exact real Git group."""
    source = Path(__file__).resolve().parents[3] / "tests/fixtures/h3_provider/fixture"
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


def test_group_install_remains_metadata_only_and_discoverable(installed_provider, monkeypatch):
    from astrid.core.extensions import registry as registry_module

    def forbidden(*_args, **_kwargs):
        pytest.fail("metadata discovery imported provider code")

    monkeypatch.setattr(registry_module, "_import_ref", forbidden)
    registry = ExtensionRegistry().load()
    rows = registry.contributions("steerable_motion.provider")
    assert [row.id for row in rows] == ["fixture.palette"]
    assert registry.resolve("steerable_motion.provider", "fixture.palette") == installed_provider.contribution
    assert pack_digest(installed_provider.root) == installed_provider.digest


def test_group_installed_provider_reaches_public_capability_projection(installed_provider):
    from astrid.core.generation.entries import describe_entry

    # The real public describe path constructs its own engine facts. Injecting
    # ProviderInputs here would bypass the exact missing host connection.
    description = describe_entry("h3", mode="i2v")
    actions = description["capabilities"].get("preprocessing_actions", {})
    assert "fixture.make_palette" in actions, (
        "the admitted, consented group provider is absent from public host capabilities"
    )
    providers = actions["fixture.make_palette"]["providers"]
    assert [row["id"] for row in providers] == ["fixture.palette"]
    assert pack_digest(installed_provider.root) == installed_provider.pin["digest"]


def test_worker_selection_carries_exact_group_installed_provider(installed_provider, tmp_path):
    from astrid.packs.runpod.machine import build_selection

    # sources=None is intentional: the production owner must find the real
    # group admission itself, rather than a test fabricating active_sources.
    archive, manifest = build_selection("h3", tmp_path / "worker-stage")
    selected = {row["pack_id"]: row for row in manifest["packs"]}
    assert "fixture" in selected, (
        "the exact group-installed provider is omitted from the worker selection"
    )
    row = selected["fixture"]
    assert row["revision"] == installed_provider.pin["commit"]
    assert row["repository"] == installed_provider.pin["source"]
    assert row["manifest_sha256"] == hashlib.sha256(
        (installed_provider.root / "pack.yaml").read_bytes()
    ).hexdigest()
    with tarfile.open(archive, "r:gz") as handle:
        assert json.load(handle.extractfile("selection.json")) == manifest
        for relative, expected_hash in row["files"].items():
            payload = handle.extractfile(f"packs/fixture/{relative}").read()
            assert hashlib.sha256(payload).hexdigest() == expected_hash
            assert payload == (installed_provider.root / relative).read_bytes()
        assert json.load(handle.extractfile("packs/fixture/PIN")) == installed_provider.pin


def test_group_extension_facts_are_exact_immutable_and_metadata_only(installed_provider, monkeypatch):
    from astrid.core.extensions import registry as registry_module
    from astrid.core.generation.engine_facts import comfyui_facts, current_extension_facts

    def forbidden(*_args, **_kwargs):
        pytest.fail("extension fact projection imported provider code")

    monkeypatch.setattr(registry_module, "_import_ref", forbidden)
    group = read_group(installed_provider.collection)
    admission = group.admissions["fixture"]
    facts = current_extension_facts(installed_provider.registry)
    assert facts["fixture.palette"] == {
        "pack_id": "fixture",
        "group_identity": {key: admission[key] for key in (
            "sourceDigest", "definitionsDigest", "committedRevision")},
        "action_ids": ("fixture.make_palette",),
        "status": "stable",
        "action_outputs": {"fixture.make_palette": ("image",)},
    }
    assert comfyui_facts(installed_provider.registry).extension_facts == facts
    with pytest.raises(TypeError):
        facts["fixture.palette"] = {}
    with pytest.raises(TypeError):
        facts["fixture.palette"]["pack_id"] = "other"
    with pytest.raises(TypeError):
        facts["fixture.palette"]["group_identity"]["sourceDigest"] = "other"
    assert isinstance(facts["fixture.palette"]["action_ids"], tuple)
    with pytest.raises(TypeError):
        facts["fixture.palette"]["action_outputs"]["fixture.make_palette"] = ()


@pytest.mark.parametrize("damage", ["source", "definitions", "group"])
def test_group_extension_facts_refuse_unadmitted_bytes(installed_provider, damage):
    from astrid.core.generation.engine_facts import current_extension_facts

    registry = installed_provider.registry
    assert "fixture.palette" in current_extension_facts(registry)
    if damage == "source":
        (installed_provider.root / "uncommitted.txt").write_text("different bytes")
    elif damage == "definitions":
        (installed_provider.root / ".build" / "definitions.json").write_text("{}")
    else:
        (installed_provider.collection / ".group.json").unlink()
    assert "fixture.palette" not in current_extension_facts(registry)


def test_group_extension_facts_follow_current_disable(installed_provider, monkeypatch):
    from astrid.core.extensions import registry as registry_module
    from astrid.core.generation.engine_facts import current_extension_facts

    registry = installed_provider.registry
    assert "fixture.palette" in current_extension_facts(registry)
    monkeypatch.setattr(registry_module, "disabled_ids", lambda: frozenset({"fixture.palette"}))
    assert "fixture.palette" not in current_extension_facts(registry)
    monkeypatch.setattr(registry_module, "disabled_ids", lambda: frozenset())
    assert "fixture.palette" in current_extension_facts(registry)


def test_group_extension_facts_reach_both_factories(installed_provider, monkeypatch, tmp_path):
    from astrid.core.generation import entries, workflows
    from astrid.core.generation.engine_facts import current_extension_facts

    expected = current_extension_facts(installed_provider.registry)
    assert "fixture.palette" in expected
    entry = entries.find_entry("h3")
    assert entry is not None
    observed = {}

    def capabilities(*, engine):
        observed["description"] = engine.extension_facts
        return {}

    class Captured(Exception):
        pass

    def build(inputs, files, out, *, engine, check_runtime=False):
        observed["build"] = engine.extension_facts
        raise Captured

    original = workflows.hook

    def hook(registry, contribution, name):
        if name == "capabilities":
            return capabilities
        return original(registry, contribution, name)

    monkeypatch.setattr(workflows, "hook", hook)
    assert entries._entry_capabilities(entry) == {}
    with pytest.raises(Captured):
        entries.build_entry({**entry, "hooks": {"build": build}}, {}, tmp_path,
                            registry=installed_provider.registry)
    assert observed == {"description": expected, "build": expected}

    # An explicitly supplied isolated registry may not be replaced with ambient discovery.
    isolated = ExtensionRegistry(roots=[], sdk_root=tmp_path / "empty-sdk",
                                 discover=lambda **_: []).load()
    with pytest.raises(Captured):
        entries.build_entry({**entry, "hooks": {"build": build}}, {}, tmp_path, registry=isolated)
    assert observed["build"] == {}
    # Scope is reset even when a hook raises.
    from astrid.core.generation.engine_facts import _BUILD_REGISTRY
    assert _BUILD_REGISTRY.get() is None


@pytest.fixture
def installed_metadata_statuses(tmp_path, monkeypatch, steerable_motion_host):
    """One real admitted pack has independent stable, beta and deprecated rows."""
    from astrid.core.pack.install import PackInstallError

    source = Path(__file__).resolve().parents[3] / "tests/fixtures/h3_provider/fixture"
    repository = Repository(tmp_path / "metadata-status-repository")
    candidate = repository.work / "packs/fixture"
    shutil.copytree(source, candidate)
    manifest_path = candidate / "pack.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["dependencies"] = {"packs": ["steerable_motion"]}
    original = candidate / "extensions/steerable_motion.provider/palette.yaml"
    for key, status in (("palette_beta", "experimental"), ("palette_retired", "deprecated")):
        value = yaml.safe_load(original.read_text(encoding="utf-8"))
        value["status"] = status
        value["admit"] = "metadata_probe.py:admit"
        if status == "deprecated":
            value["deprecated"] = {"since": "2026-01-01", "use": "fixture.palette"}
        relative = f"extensions/steerable_motion.provider/{key}.yaml"
        (candidate / relative).write_text(yaml.safe_dump(value, sort_keys=False), encoding="utf-8")
        manifest["resources"].append({"kind": "extension", "path": relative})
    # Importing or calling this declared provider code is never metadata discovery.
    (candidate / "metadata_probe.py").write_text(
        "raise AssertionError('metadata projection imported provider code')\n"
        "def admit(*args, **kwargs):\n"
        "    raise AssertionError('metadata projection called admit')\n", encoding="utf-8")
    manifest["resources"].append({"kind": "implementation", "path": "metadata_probe.py"})
    manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    repository.publish()
    digest = pack_digest(candidate)
    collection = Path.home() / "Astrid/packs"
    options = dict(packs={"fixture": "packs/fixture"},
                   expected_digests={"fixture": digest}, refresh=accepted_refresh,
                   **_host_dependency(steerable_motion_host))
    consent = []
    with pytest.raises(PackInstallError) as refused:
        install(repository, collection, **options,
                consent=lambda preview: consent.append(preview) or False)
    assert refused.value.code == "user_cancelled"
    assert "fixture" not in read_group(collection).paths
    result = install(repository, collection, **options,
                     consent=lambda preview: consent.append(preview) or True)
    assert len(consent) == 2
    root = result.paths["fixture"]
    pin = read_pin(root / "PIN")
    assert pin["commit"] == repository.commit
    assert pin["digest"] == digest == pack_digest(root)
    registry = ExtensionRegistry().load()
    expected = {"fixture.palette": "stable", "fixture.palette_beta": "experimental",
                "fixture.palette_retired": "deprecated"}
    contributions = {key: registry.resolve("steerable_motion.provider", key) for key in expected}
    return SimpleNamespace(root=root, collection=collection, registry=registry,
                           contributions=contributions, expected=expected)


def test_mixed_status_metadata_projects_without_selection_or_admit(
        installed_metadata_statuses, steerable_motion_host, monkeypatch):
    from astrid.core.extensions import registry as registry_module
    from astrid.core.generation.engine_facts import comfyui_facts
    from tests.helpers.steerable_motion import import_module

    host_provider_inputs = import_module(steerable_motion_host, "providers.contributions").host_provider_inputs

    def forbidden(*_args, **_kwargs):
        pytest.fail("metadata discovery imported provider code")

    monkeypatch.setattr(registry_module, "_import_ref", forbidden)
    installed = installed_metadata_statuses
    # The ordinary registry continues to hide beta contributions by default.
    assert {row.id for row in installed.registry.contributions("steerable_motion.provider")} == {
        "fixture.palette", "fixture.palette_retired"}
    engine = comfyui_facts(installed.registry)
    assert {key: row["status"] for key, row in engine.extension_facts.items()} == installed.expected
    assert {key for key, row in engine.extension_facts.items() if row["status"] == "stable"} == {
        "fixture.palette"}
    projected = host_provider_inputs(engine)
    assert {row.id for row in projected.contributions} == set(installed.expected)
    assert all(row.admit is None for row in projected.contributions)
    assert projected.selected == projected.used_kinds == ()
    assert projected.parameters == {}
    assert projected.admitted_actions == ("fixture.make_palette",)
