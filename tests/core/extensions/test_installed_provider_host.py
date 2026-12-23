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
from tests.helpers.steerable_motion import host_dependency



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
        refresh=accepted_refresh, **host_dependency(steerable_motion_host),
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


# Plan 32 R18-3 exercises the actual registry, pack parser and machine protocol.
# The provider is generated in each admitted root; importing it leaves a marker
# outside its tree so a premature import is observable even when binding fails.
_MACHINE_SOURCE = """
from pathlib import Path
Path({marker!r}).touch()

class Owner:
    def __init__(self, roots, holds, credentials, environ):
        self.roots, self.holds = roots, holds
        self.credentials, self.environ = credentials, environ
        self.observed = self.closed = 0
        self.fail = False

    def get(self, *, kind, engine, preferences, job):
        return self

    def observe(self):
        self.observed += 1
        if self.fail:
            raise RuntimeError("offline")

    def close(self):
        self.closed += 1
        if self.fail:
            raise RuntimeError("close failed")

    def begin(self, lease, cancel): pass
    def done(self, lease): pass

class Machine:
    def binding(self, *, pack_roots, holds, credentials, environ):
        return Owner(pack_roots, holds, credentials, environ)

    def validate_policy(self, policy):
        if policy.get("engine") != "fixture":
            raise ValueError("unsupported fixture engine")

    def for_host(self, adapter, *, begin, done): return self
    def claim(self, job, *, cancelled): pass
    def start(self, lease, job, *, cancelled): pass
    def poll(self, run): pass
    def describe(self, lease): pass
    def fetch(self, run, destination): pass
    def cancel(self, run): pass
    def release(self, lease, warm): pass

class PerCall(Machine):
    def for_host(self, adapter): return self
    def submit(self, job, *, cancelled, before_paid_call=None): pass
    def recover(self, attempt): pass
    def poll(self, call_id): pass
    def describe(self, call_id): pass
    def cancel(self, call_id): pass
    def fetch(self, call_id, destination): pass

MACHINE = Machine()
CALL = PerCall()
"""


@pytest.fixture
def machine_pack(tmp_path, monkeypatch):
    import hashlib
    import socket

    def forbidden(*args):
        pytest.fail("machine binding attempted network I/O")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.delenv("ASTRID_PACKS_PATH", raising=False)
    collection = tmp_path / "selected"

    def create(pack="fixture_machine", kind="alpha", *, entry="driver.py:MACHINE", lifecycle="retained"):
        root = collection / pack
        folder = root / "extensions/generation.machine"
        folder.mkdir(parents=True)
        marker = tmp_path / f"imported-{pack}"
        driver = folder / "driver.py"
        driver.write_text(_MACHINE_SOURCE.format(marker=str(marker)), encoding="utf-8")
        manifest = folder / f"{kind}.yaml"
        manifest.write_text(
            f"api: 2\nsummary: Run offline\nexample: test\neffects: edit\nentry: {entry}\n"
            f"lifecycle: {lifecycle}\npaid: false\n", encoding="utf-8")
        (root / "pack.yaml").write_text(
            f"schema_version: 3\nid: {pack}\nname: Fixture\nversion: 1.0.0\n"
            "description: Local test machine\npack_api: '2.0'\npermissions: []\n"
            "documentation: {kind: none, reason: Test fixture}\n"
            "dependencies: {packs: [generation]}\n"
            f"resources:\n  - kind: extension\n    path: extensions/generation.machine/{kind}.yaml\n",
            encoding="utf-8")
        digest = hashlib.sha256(manifest.read_bytes()).hexdigest()[:12]
        policy = dict(kind=kind, engine="fixture", lifecycle=lifecycle, paid=False,
                      machine_ref=f"{pack}.{kind}@1.0.0#{digest}", pack_digest=pack_digest(root))
        return SimpleNamespace(root=root, marker=marker, driver=driver, policy=policy)

    return create


def test_machine_owners_alternate_without_sharing_credentials_leases_or_polls(machine_pack, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from astrid.core.execution.generic_host import CleanupUncertainError, GenericPackHost, HostError

    first = machine_pack()
    second = machine_pack("compute", "beta")
    monkeypatch.setenv("ASTRID_MACHINE_LIVENESS_SECONDS", "10")
    monkeypatch.setenv("BETA_KEY", "ambient-fake")
    host = GenericPackHost(pack_roots=[first.root.parent],
                           credential_source={"ALPHA_KEY": "fake-a", "BETA_KEY": "fake-b"})
    slot = GenericPackHost(pack_roots=[])
    slot._handoff_accounting_owner = host
    try:
        alpha, machine = host._host_target_bindings("alpha", policy=first.policy, with_machine=True)
        assert machine.contribution.ref == first.policy["machine_ref"]
        assert first.marker.exists() and not second.marker.exists()
        alpha.fail = True
        host._observe_machines(100)
        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(instance._host_target_bindings, "beta", policy=second.policy)
                     for instance in (slot, host)]
            beta = calls[0].result()
            assert calls[1].result() is beta
        assert slot._host_target_bindings("alpha", policy=first.policy) is alpha
        assert alpha is not beta
        assert alpha.roots == (first.root,) and beta.roots == (second.root,)
        assert "BETA_KEY" not in alpha.environ
        assert alpha.credentials("ALPHA_KEY") == "fake-a"
        assert beta.credentials("BETA_KEY") == "fake-b"
        with pytest.raises(ValueError, match="credential"):
            alpha.credentials("BETA_KEY")
        with pytest.raises(ValueError, match="credential"):
            beta.credentials("ALPHA_KEY")
        # Identical local lease keys must still belong to separate owner locks.
        leases = [(binding, binding.holds.lease("same", stop=lambda: None, lock=threading.RLock()))
                  for binding in (alpha, beta)]
        for binding, lease in leases:
            binding.holds.release(lease, holding=None, idle_seconds=0)
        for instance in (host, slot):
            instance._observe_machines(101)
            instance._observe_machines(102)
        assert (alpha.observed, beta.observed) == (1, 1)
        host._observe_machines(111)
        assert (alpha.observed, beta.observed) == (2, 2)
        slot.shutdown()
        assert (alpha.closed, beta.closed) == (0, 0)
    finally:
        if first.marker.exists():
            with pytest.raises(CleanupUncertainError):
                host.shutdown()
        else:
            host.shutdown()
    with pytest.raises(CleanupUncertainError):
        host.shutdown()
    host._observe_machines(200)
    assert (alpha.observed, beta.observed) == (2, 2)
    assert (alpha.closed, beta.closed) == (1, 1)
    with pytest.raises(HostError, match="shutdown"):
        host._host_target_bindings("alpha", policy=first.policy)


def test_machine_admission_is_rechecked_before_import_and_owner_reuse(machine_pack, monkeypatch):
    from astrid.core.execution.generic_host import GenericPackHost
    from astrid.core.extensions import registry

    fixture = machine_pack()
    generation = Path(__file__).resolve().parents[3] / "astrid/packs/generation"
    host = GenericPackHost(pack_roots=[fixture.root, generation])
    try:
        # Discovery pins an independent digest. A changed policy cannot
        # authorize changed provider code under the same sidecar reference.
        host.discover()
        assert host._discovered_source_inventory[str(fixture.root)][0] == fixture.policy["pack_digest"]
        for change in ({"machine_ref": "old"}, {"paid": 0}, {"pack_digest": "0" * 64},
                       {"lifecycle": "per_call"}, {"kind": "other"}):
            with pytest.raises(ValueError, match="policy"):
                host._host_target_bindings("alpha", policy={**fixture.policy, **change})
        with pytest.raises(ValueError, match="policy"):
            host._host_target_bindings("alpha")
        source = fixture.driver.read_bytes()
        fixture.driver.write_bytes(source + b"\n")
        with pytest.raises(ValueError, match="inventory"):
            host._host_target_bindings("alpha", policy={**fixture.policy, "pack_digest": pack_digest(fixture.root)})
        fixture.driver.write_bytes(source)
        assert not fixture.marker.exists()
        binding = host._host_target_bindings("alpha", policy=fixture.policy)
        assert fixture.marker.exists()
        with pytest.raises(ValueError, match="unsupported fixture engine"):
            host._host_target_bindings("alpha", policy={**fixture.policy, "engine": "wrong"})
        monkeypatch.setattr(registry, "disabled_ids", lambda: frozenset({"fixture_machine.alpha"}))
        with pytest.raises(ValueError, match="disabled"):
            host._host_target_bindings("alpha", policy=fixture.policy)
        assert binding.observed == binding.closed == 0
    finally:
        host.shutdown()


def test_machine_update_at_same_path_uses_admitted_driver_across_hosts(machine_pack):
    import os
    import py_compile

    from astrid.core.execution.generic_host import GenericPackHost
    from astrid.core.generation.placement import Placement, admit_placement

    fixture = machine_pack()
    generation = Path(__file__).resolve().parents[3] / "astrid/packs/generation"
    roots = [fixture.root, generation]

    def admit():
        return admit_placement(Placement(kind="alpha"), extra_pack_roots=(str(fixture.root.parent),))

    original = admit()
    original.check_policy(fixture.policy)
    first = GenericPackHost(pack_roots=roots)
    try:
        first.discover()
        old_owner = first._host_target_bindings("alpha", policy=fixture.policy)
    finally:
        first.shutdown()

    # Even timestamp-based bytecode looks current after this same-size replacement.
    driver = fixture.driver
    stamp = driver.stat()
    py_compile.compile(
        str(driver), doraise=True, invalidation_mode=py_compile.PycInvalidationMode.TIMESTAMP
    )
    driver.write_bytes(driver.read_bytes().replace(b'"fixture"', b'"updated"'))
    os.utime(driver, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert driver.stat().st_size == stamp.st_size
    current = admit()
    assert current.contribution.ref == original.contribution.ref
    assert current.digest != original.digest
    policy = {**fixture.policy, "pack_digest": current.digest, "engine": "updated"}
    second = GenericPackHost(pack_roots=roots)
    try:
        second.discover()
        owner = second._host_target_bindings("alpha", policy=policy)
        assert type(owner) is not type(old_owner)
        current.check_policy(policy)
        with pytest.raises(ValueError, match="unsupported fixture engine"):
            current.check_policy({**policy, "engine": "fixture"})
        # The registry's adapted-entry cache must also follow source changes
        # when only the driver changes, leaving its metadata snapshot intact.
        original.registry.entry(original.contribution).validate_policy(policy)
    finally:
        second.shutdown()


@pytest.mark.parametrize("caller", ["host", "placement"])
def test_machine_entry_refuses_driver_change_after_admission(machine_pack, monkeypatch, caller):
    from astrid.core.execution.target_provider import resolve_target_provider
    from astrid.core.extensions.registry import ExtensionUnavailable
    from astrid.core.generation.placement import Placement, admit_placement

    fixture = machine_pack()
    entry = ExtensionRegistry.entry

    def replace_before_import(registry, contribution, **kwargs):
        fixture.driver.write_bytes(fixture.driver.read_bytes() + b"# changed after admission\n")
        return entry(registry, contribution, **kwargs)

    monkeypatch.setattr(ExtensionRegistry, "entry", replace_before_import)
    with pytest.raises(ExtensionUnavailable, match="machine source changed") as error:
        if caller == "host":
            resolve_target_provider("alpha", (fixture.root,), policy=fixture.policy)
        else:
            placement = admit_placement(
                Placement(kind="alpha"), extra_pack_roots=(str(fixture.root.parent),)
            )
            placement.check_policy(fixture.policy)
    assert error.value.reason == "custody"
    assert not fixture.marker.exists()


def test_machine_entries_share_driver_only_within_one_verified_pack(machine_pack):
    from astrid.core.generation.placement import Placement, admit_placement

    fixture = machine_pack()
    folder = fixture.driver.parent
    (folder / "beta.yaml").write_text(
        (folder / "alpha.yaml").read_text().replace(":MACHINE", ":CALL").replace("retained", "per_call"))
    manifest = fixture.root / "pack.yaml"
    manifest.write_text(
        manifest.read_text() + "  - kind: extension\n    path: extensions/generation.machine/beta.yaml\n"
    )

    def activate(kind):
        admission = admit_placement(Placement(kind=kind), extra_pack_roots=(str(fixture.root.parent),))
        admission.check_policy({"kind": kind, "engine": "fixture"})

    activate("alpha")
    fixture.marker.unlink()
    activate("beta")
    assert not fixture.marker.exists(), "a shared entry must not reinitialize module state"
    (fixture.root / "settings.txt").write_text("new pack revision")
    activate("beta")
    assert fixture.marker.exists(), "a new pack digest must not inherit the previous module state"


@pytest.mark.parametrize("reason", ["ambiguous", "disabled", "outside", "escaped", "symlink", "foreign", "pin"])
def test_machine_rejects_untrusted_source_before_import(machine_pack, monkeypatch, tmp_path, reason):
    from astrid.core.execution.target_provider import resolve_target_provider
    from astrid.core.extensions import registry

    fixture = machine_pack(entry="foreign_package.driver:MACHINE" if reason == "foreign" else "driver.py:MACHINE")
    roots = (fixture.root.parent,)
    if reason == "ambiguous":
        other = machine_pack("neighbor")
    elif reason == "disabled":
        monkeypatch.setattr(registry, "disabled_ids", lambda: frozenset({"fixture_machine.alpha"}))
    elif reason == "outside":
        monkeypatch.setenv("ASTRID_PACKS_PATH", str(fixture.root.parent))
        roots = (tmp_path / "not-selected",)
    elif reason == "escaped":
        outside = fixture.driver.rename(tmp_path / "driver.py")
        fixture.driver.symlink_to(outside)
    elif reason == "symlink":
        link = tmp_path / "linked"
        link.symlink_to(fixture.root, target_is_directory=True)
        roots = (link,)
    elif reason == "foreign":
        package = tmp_path / "foreign_package"
        package.mkdir()
        (package / "__init__.py").write_text(f"from pathlib import Path\nPath({str(fixture.marker)!r}).touch()\n")
        monkeypatch.syspath_prepend(str(tmp_path))
    elif reason == "pin":
        (fixture.root / "PIN").write_text("uncommitted\n")
    with pytest.raises(ValueError):
        resolve_target_provider("alpha", roots, policy=fixture.policy)
    assert not fixture.marker.exists()
    if reason == "ambiguous":
        assert not other.marker.exists()


def test_machine_package_must_resolve_to_admitted_root_before_initializer(machine_pack, tmp_path, monkeypatch):
    import astrid.packs
    from astrid.core.execution.target_provider import resolve_target_provider

    fixture = machine_pack(entry="astrid.packs.fixture_machine.driver:MACHINE")
    package = tmp_path / "shadow/fixture_machine"
    package.mkdir(parents=True)
    (package / "__init__.py").write_text(f"from pathlib import Path\nPath({str(fixture.marker)!r}).touch()\n")
    (package / "driver.py").write_bytes(fixture.driver.read_bytes())
    monkeypatch.setattr(astrid.packs, "__path__", [str(package.parent), *astrid.packs.__path__])
    with pytest.raises(ValueError, match="imports do not match"):
        resolve_target_provider("alpha", (fixture.root,), policy=fixture.policy)
    assert not fixture.marker.exists()


def test_per_call_owner_is_never_observed_as_a_lease(machine_pack):
    from astrid.core.execution.generic_host import GenericPackHost

    fixture = machine_pack(entry="driver.py:CALL", lifecycle="per_call")
    host = GenericPackHost(pack_roots=[fixture.root])
    try:
        binding, machine = host._host_target_bindings("alpha", policy=fixture.policy, with_machine=True)
        assert machine.lifecycle == "per_call"
        host._observe_machines(100)
        assert binding.observed == 0
    finally:
        host.shutdown()
    assert binding.closed == 1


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
                   **host_dependency(steerable_motion_host))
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
