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


@pytest.fixture
def installed_provider(tmp_path, monkeypatch):
    """Publish the maintained provider fixture as an exact real Git group."""
    source = Path(__file__).resolve().parents[3] / "tests/fixtures/h3_provider/fixture"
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
    # Do not let unrelated ambient roots supplement the installed group.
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


def test_group_install_remains_metadata_only_and_discoverable(installed_provider, monkeypatch):
    from astrid.core.extensions import registry as registry_module

    def forbidden(*_args, **_kwargs):
        pytest.fail("metadata discovery imported provider code")

    monkeypatch.setattr(registry_module, "_import_ref", forbidden)
    registry = ExtensionRegistry().load()
    rows = registry.contributions("h3_av.provider")
    assert [row.id for row in rows] == ["fixture.palette"]
    assert registry.resolve("h3_av.provider", "fixture.palette") == installed_provider.contribution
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
