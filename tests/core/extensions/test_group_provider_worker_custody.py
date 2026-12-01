"""116-P1-C draft: exact group identity at the retained worker boundary.

The positive fixture uses the existing legacy executor grant contract. The
ordinary H3 provider fixture is separately shown to receive no grant: its v3
action definitions need the protected producer/consumer integration first.
No test supplies a fabricated active source or replaces a custody verifier.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from astrid.core.execution import generic_host as host_module
from astrid.core.extensions.registry import ExtensionRegistry, ExtensionUnavailable
from astrid.core.extensions.scopes import Root
from astrid.core.pack.identity import pack_digest, read_pin
from astrid.core.pack.transaction import read_group
from tests.core.pack.test_transaction import (
    Repository,
    _provider_contribution,
    _provider_point,
    accepted_refresh,
    install,
)
from tests.test_generic_host import FakeRuntime, _write_manifest


def _owner_capture(collection, tmp_path):
    from runtime_protocol.external_pack_sources import OwnerSourceCapture
    from runtime_protocol.verified_host_launch import _RuntimeExternalSources

    support = tmp_path / "support"
    preparation = {
        "operation_id": "p1c-operation", "channel_id": "p1c-channel",
        "owner_epoch": "p1c-owner", "custody_scope": str(tmp_path / "custody"),
        "profile": {"workspace_uuid": "p1c-workspace", "support_root": str(support),
                    "host_launch": {"pack_root": str(Path(host_module.__file__).parents[2] / "packs"),
                                    "additional_pack_roots": []}},
    }
    capture = OwnerSourceCapture(preparation=preparation,
        config={"support_root": str(support), "installed_pack_root": str(collection)})
    custody = host_module._RuntimeSourceCustody(_RuntimeExternalSources(capture.payload))
    custody.bind(preparation)
    return capture, custody


@pytest.fixture
def installed(tmp_path, monkeypatch):
    monkeypatch.delenv("ASTRID_PACKS_PATH", raising=False)
    repository = Repository(tmp_path / "repository")
    repository.write_pack("custody_provider", "exact admitted source\n")
    source = repository.work / "packs/custody_provider"
    _provider_point(source)
    _provider_contribution(source, owner="custody_provider")
    manifest_path = _write_manifest(source / "executors/execute", capability_id="custody_provider.execute")
    manifest = json.loads(manifest_path.read_text())
    manifest["command"] = {"argv": ["{python_exec}", "-m", "astrid.packs.custody_provider.emit"]}
    manifest["outputs"] = []
    manifest_path.write_text(json.dumps(manifest))
    (source / "emit.py").write_text(
        "import json, os\nprint(json.dumps({'value': 'admitted', 'pid': os.getpid(), 'file': __file__}))\n")
    repository.publish()
    collection = tmp_path / "installed"
    consent = []
    result = install(repository, collection, packs={"custody_provider": "packs/custody_provider"},
        consent=lambda preview: consent.append(preview) or True, refresh=accepted_refresh)
    assert consent
    root = result.paths["custody_provider"]
    group = read_group(collection)
    admission = group.admissions["custody_provider"]
    registry = ExtensionRegistry(roots=[Root("installed", collection, True, "fixture")],
                                 sdk_root=tmp_path / "no-sdk").load()
    contribution = registry.resolve("custody_provider.provider", "custody_provider.provider")
    assert contribution.path == root / "extensions/custody_provider.provider/provider.yaml"
    host = host_module.GenericPackHost(pack_roots=[root], client=FakeRuntime())
    records = host.discover()
    assert [record.id for record in records] == ["custody_provider.execute"]
    capture, custody = _owner_capture(collection, tmp_path)
    assert capture.refusals == []
    expected = {contribution.id: {
        "pack_id": "custody_provider",
        "group_identity": {key: admission[key] for key in (
            "sourceDigest", "definitionsDigest", "committedRevision")},
        "action_ids": (),
    }}
    return SimpleNamespace(repository=repository, root=root, collection=collection, registry=registry,
        contribution=contribution, expected=expected, custody=custody, capture=capture,
        record=records[0], host=host)


def _worker(case, source, tmp_path):
    """Use the real private descriptor and worker CLI; no loader/launch mock."""
    from astrid.core.execution import generic_host_worker as worker

    relocated = host_module._relocate_pack_record(case.record, case.root, source.pack_root)
    with case.custody.descriptor(relocated) as channel:
        selected = json.loads(channel.read())
        channel.seek(0)
        control = worker.captured_pack_command(selected, ["-m", "astrid.packs.custody_provider.emit"])
        return subprocess.run(
            [sys.executable, "-I", "-m", "astrid.core.execution.generic_host_worker",
             "--external-source-fd", str(channel.fileno()), "--pack-command", control],
            pass_fds=(channel.fileno(),), cwd=tmp_path, capture_output=True, text=True, timeout=30)


def test_group_provider_capture_keeps_exact_identity_through_real_worker(installed, tmp_path):
    from astrid.core.extensions.worker_custody import capture_group_providers

    original_pin = (installed.root / "PIN").read_bytes()
    original_definitions = (installed.root / ".build/definitions.json").read_bytes()
    with capture_group_providers(installed.registry, installed.expected, custody=installed.custody) as sources:
        assert len(sources) == 1
        source = sources[0]
        assert source.pack_root != installed.root
        assert source.installed_root == installed.root
        assert source.group_identity == installed.expected[installed.contribution.id]["group_identity"]
        assert source.contribution_ids == (installed.contribution.id,)
        assert source.action_ids == ()
        assert pack_digest(source.pack_root) == source.group_identity["sourceDigest"]
        assert (source.pack_root / "PIN").read_bytes() == original_pin
        assert source.definitions_bytes == original_definitions
        assert not (source.pack_root / ".build").exists()
        with pytest.raises(TypeError):
            source.group_identity["committedRevision"] = 0
        result = _worker(installed, source, tmp_path)
        assert result.returncode == 0, result.stderr
        value = json.loads(result.stdout)
        assert value["value"] == "admitted"
        assert value["pid"] != os.getpid()
        assert Path(value["file"]) == source.pack_root / "emit.py"
    assert not source.pack_root.exists()
    assert (installed.root / "PIN").read_bytes() == original_pin
    assert (installed.root / ".build/definitions.json").read_bytes() == original_definitions


def test_explicit_worker_selection_transports_the_captured_bytes(installed, tmp_path):
    from astrid.core.extensions.worker_custody import capture_group_providers
    from astrid.packs.runpod.machine import build_selection

    with capture_group_providers(installed.registry, installed.expected, custody=installed.custody) as sources:
        archive, manifest = build_selection(None, tmp_path / "stage", sources=sources)
        assert [row["pack_id"] for row in manifest["packs"]] == ["custody_provider"]
        row = manifest["packs"][0]
        pin = read_pin(installed.root / "PIN")
        assert row["revision"] == pin["commit"]
        assert row["repository"] == pin["source"]
        with tarfile.open(archive, "r:gz") as handle:
            assert json.load(handle.extractfile("selection.json")) == manifest
            for name, digest in row["files"].items():
                payload = handle.extractfile("packs/custody_provider/" + name).read()
                assert hashlib.sha256(payload).hexdigest() == digest
                assert payload == (sources[0].pack_root / name).read_bytes()


@pytest.mark.parametrize("identity", ["sourceDigest", "definitionsDigest", "committedRevision", "pack_id", "action_ids"])
def test_mismatched_expectation_refuses_before_capture(installed, monkeypatch, identity):
    from astrid.core.extensions.worker_custody import capture_group_providers

    expected = copy.deepcopy(installed.expected)
    row = expected[installed.contribution.id]
    if identity in {"sourceDigest", "definitionsDigest"}:
        row["group_identity"][identity] = "f" * 64
    elif identity == "committedRevision":
        row["group_identity"][identity] += 1
    elif identity == "pack_id":
        row[identity] = "foreign"
    else:
        row[identity] = ("custody_provider.unadmitted",)
    monkeypatch.setattr(host_module, "_portable_pack_capture", lambda *_a, **_kw: pytest.fail("capture reached"))
    with pytest.raises(ExtensionUnavailable):
        with capture_group_providers(installed.registry, expected, custody=installed.custody):
            pytest.fail("mismatched provider reached execution")


@pytest.mark.parametrize("damage", ["absent", "source", "definitions", "pin", "group", "disabled", "revision"])
def test_changed_or_absent_admission_refuses_before_capture(installed, monkeypatch, damage):
    from runtime_protocol.verified_host_launch import HostLaunchError

    from astrid.core.extensions import registry as registry_module
    from astrid.core.extensions.worker_custody import capture_group_providers

    if damage == "absent":
        installed.contribution.path.unlink()
    elif damage == "source":
        (installed.root / "emit.py").write_text("raise AssertionError('changed')\n")
    elif damage == "definitions":
        (installed.root / ".build/definitions.json").write_text("{}")
    elif damage == "pin":
        pin = json.loads((installed.root / "PIN").read_text())
        pin["source"] = "https://example.invalid/foreign.git"
        (installed.root / "PIN").write_text(json.dumps(pin) + "\n")
    elif damage == "group":
        (installed.collection / ".group.json").unlink()
    elif damage == "disabled":
        monkeypatch.setattr(registry_module, "disabled_ids", lambda: frozenset({installed.contribution.id}))
    else:
        path = installed.collection / ".group.json"
        group = json.loads(path.read_text())
        group["revision"] += 1
        group["admissions"]["custody_provider"]["committedRevision"] += 1
        path.write_text(json.dumps(group))
    monkeypatch.setattr(host_module, "_portable_pack_capture", lambda *_a, **_kw: pytest.fail("capture reached"))
    with pytest.raises((ExtensionUnavailable, host_module.HostError, HostLaunchError, OSError, ValueError)):
        with capture_group_providers(installed.registry, installed.expected, custody=installed.custody):
            pytest.fail("changed provider reached execution")


@pytest.mark.parametrize("untrusted", [None, "listing", "manifest", "duck"])
def test_group_metadata_never_supplies_runtime_authority(installed, untrusted):
    from astrid.core.extensions.worker_custody import capture_group_providers

    impostor = {
        None: None, "listing": installed.expected,
        "manifest": {"digest": pack_digest(installed.root)},
        "duck": SimpleNamespace(verify=installed.custody.verify, source_for=installed.custody.source_for),
    }[untrusted]
    with pytest.raises(ExtensionUnavailable, match="Runtime"):
        with capture_group_providers(installed.registry, installed.expected, custody=impostor):
            pytest.fail("untrusted provider reached execution")


def test_worker_rejects_modified_private_snapshot(installed, tmp_path):
    from astrid.core.extensions.worker_custody import capture_group_providers

    with capture_group_providers(installed.registry, installed.expected, custody=installed.custody) as sources:
        (sources[0].pack_root / "emit.py").write_text("print('untrusted')\n")
        result = _worker(installed, sources[0], tmp_path)
        assert result.returncode != 0
        assert "external snapshot differs from Runtime-selected bytes" in result.stderr
        assert result.stdout == ""


def test_provider_without_retained_grant_refuses_even_with_current_group(tmp_path, monkeypatch):
    """A different owner's empty selection grants no trust to this installed pack."""
    from astrid.core.extensions.worker_custody import capture_group_providers

    monkeypatch.delenv("ASTRID_PACKS_PATH", raising=False)
    repository = Repository(tmp_path / "repository")
    fixture = Path(__file__).resolve().parents[2] / "fixtures/h3_provider/fixture"
    source = repository.work / "packs/fixture"
    shutil.copytree(fixture, source)
    manifest = yaml.safe_load((source / "pack.yaml").read_text())
    manifest["dependencies"] = {"packs": ["h3_av"]}
    (source / "pack.yaml").write_text(yaml.safe_dump(manifest))
    repository.publish()
    collection = tmp_path / "installed"
    result = install(repository, collection, packs={"fixture": "packs/fixture"},
                     consent=lambda _preview: True, refresh=accepted_refresh)
    root = result.paths["fixture"]
    other_collection = tmp_path / "other-installed"
    other_collection.mkdir()
    _capture, custody = _owner_capture(other_collection, tmp_path)
    assert custody.source_for(root) is None
    registry = ExtensionRegistry(roots=[Root("installed", collection, True, "fixture")]).load()
    contribution = registry.resolve("h3_av.provider", "fixture.palette")
    group = read_group(collection)
    expected = {contribution.id: {"pack_id": "fixture", "action_ids": ("fixture.make_palette",),
        "group_identity": {key: group.admissions["fixture"][key] for key in (
            "sourceDigest", "definitionsDigest", "committedRevision")}}}
    with pytest.raises(ExtensionUnavailable, match="Runtime"):
        with capture_group_providers(registry, expected, custody=custody):
            pytest.fail("a provider excluded by Runtime reached worker execution")


def test_capture_cleanup_preserves_source_when_consumer_raises(installed):
    from astrid.core.extensions.worker_custody import capture_group_providers

    before = pack_digest(installed.root)
    with pytest.raises(RuntimeError, match="consumer failed"):
        with capture_group_providers(installed.registry, installed.expected, custody=installed.custody) as sources:
            snapshot = sources[0].pack_root
            assert snapshot.is_dir()
            raise RuntimeError("consumer failed")
    assert not snapshot.exists()
    assert pack_digest(installed.root) == before


def test_changed_source_after_capture_refuses_before_worker_launch(installed, tmp_path):
    from runtime_protocol.verified_host_launch import HostLaunchError

    from astrid.core.extensions.worker_custody import capture_group_providers

    with pytest.raises((host_module.HostError, HostLaunchError)):
        with capture_group_providers(installed.registry, installed.expected, custody=installed.custody) as sources:
            (installed.root / "emit.py").write_text("print('changed live bytes')\n")
            _worker(installed, sources[0], tmp_path)
            pytest.fail("changed source reached the worker")
    assert not sources[0].pack_root.exists()
