"""38-L8 prep: fresh registration and refused registration evidence.

A registration is authority only when its evidence is present, well formed,
current, from this support root and bound to this boot manifest.  Legacy or
malformed records are diagnostic only.  The attempt-binding check that needs
the landed Runtime pair is a strict xfail.
"""
from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import pytest

from astrid.core._shared.boot_manifest import load_boot_manifest_hash
from astrid.sdk import host_bootstrap
from tests.sdk.test_host_recovery import Harness

XFAIL = dict(strict=True, reason="38-L8 prep: needs landed Runtime pair")


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    """A support root with no registration yet."""
    instance = Harness(tmp_path, monkeypatch)
    yield instance
    instance.cleanup()


def test_fresh_registration_works_and_binds_the_manifest(fresh):
    receipt = fresh.ensure()

    assert receipt["host_status"] == "ready"
    assert receipt["host_executor_id"] == host_bootstrap.PACK_HOST_ACTOR
    state = fresh.marker()
    assert state["pid"] == receipt["host_pid"]
    assert state["ready_file"] == receipt["host_ready_file"]
    assert state["source_checkout_digest"] == receipt["host_source_checkout_digest"]
    assert state["source_closure_digest"] == receipt["host_source_closure_digest"]
    assert state["runtime_instance_id"] == receipt["host_runtime_instance_id"]
    assert state["runtime_epoch"] == receipt["host_runtime_epoch"]
    assert state["boot_manifest_path"] == receipt["host_boot_manifest_path"]
    assert state["boot_manifest_hash"] == receipt["host_boot_manifest_hash"]
    assert receipt["host_boot_manifest_hash"] == load_boot_manifest_hash(
        Path(state["boot_manifest_path"]), support_root=fresh.support)
    assert state["pid"] == receipt["host_pid"]


def test_missing_worker_credential_file_is_refused(fresh):
    fresh.credential.unlink()
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="handoff is unavailable"):
        fresh.ensure()
    assert fresh.launches == []


def test_empty_worker_credential_is_refused(fresh):
    fresh.credential.write_text("", encoding="utf-8")
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="could not verify runtime identity"):
        fresh.ensure()
    assert fresh.launches == []


def test_worker_credential_with_open_permissions_is_refused(fresh):
    os.chmod(fresh.credential, 0o644)
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="handoff is unavailable"):
        fresh.ensure()
    assert fresh.launches == []


def test_symlinked_worker_credential_is_refused(fresh):
    real = fresh.credential.with_name("real.token")
    fresh.credential.rename(real)
    fresh.credential.symlink_to(real)
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="handoff is unsafe"):
        fresh.ensure()
    assert fresh.launches == []


def test_missing_source_checkout_is_refused(fresh):
    fresh.value["source_checkout"] = str(fresh.tmp / "absent")
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="handoff is unavailable"):
        fresh.ensure()
    assert fresh.launches == []


def test_malformed_registration_is_diagnostic_and_never_attached(fresh):
    state_path = fresh.support / "generic-host.json"
    state_path.write_text("{not json", encoding="utf-8")
    (fresh.support / "generic-host.ready.json").write_text("{not json", encoding="utf-8")

    receipt = fresh.ensure()

    assert receipt["host_status"] == "ready"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["support_root"] == str(fresh.support)
    assert state["boot_manifest_hash"] == receipt["host_boot_manifest_hash"]


def test_registration_from_another_root_is_dropped_without_signalling(fresh, monkeypatch):
    other = fresh.tmp / "other-root"
    other.mkdir()
    state_path = fresh.support / "generic-host.json"
    ready_path = fresh.support / "generic-host.ready.json"
    state_path.write_text(json.dumps({"support_root": str(other), "pid": 4321}), encoding="utf-8")
    ready_path.write_text(json.dumps({"support_root": str(other), "pid": 4321}), encoding="utf-8")
    monkeypatch.setattr(host_bootstrap, "_stop_group",
                        lambda *_args, **_kwargs: pytest.fail("signalled a foreign pid"))

    receipt = fresh.ensure()

    assert receipt["host_status"] == "ready"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["support_root"] == str(fresh.support)
    assert other.is_dir()


def _attach_inputs(tmp_path):
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    worker = tmp_path / "credentials" / "astrid-pack-host.token"
    worker.parent.mkdir()
    worker.write_text("worker", encoding="utf-8")
    shared = {
        "endpoint": "http://127.0.0.1:50931", "executor_id": host_bootstrap.PACK_HOST_ACTOR,
        "ready_file": str(tmp_path / "generic-host.ready.json"), "credential_file": str(worker),
        "support_root": str(tmp_path), "runtime_instance_id": "rt-1", "runtime_epoch": 1,
        "schema_digest": "schema-1", "source_checkout": str(checkout),
        "source_checkout_digest": "digest-1", "source_closure_digest": "closure-1",
        "source_inventory_identity": "", "boot_manifest_path": str(tmp_path / "boot-manifest.json"),
        "boot_manifest_hash": "hash-1", "python_executable": "/venv/bin/python",
    }
    current = {**shared, "pid": 4321, "process_birth_id": "windows-creation:1234",
               "runtime_service_launch_id": "b" * 32}
    ready = {**shared, "status": "ready", "pid": 4321, "process_birth_id": "windows-creation:1234"}
    return current, ready, dict(shared)


@pytest.mark.parametrize(("fault", "key"), [
    ("ready-not-ready", "ready.status"),
    ("ready-pid", "ready.pid"),
    ("ready-birth", "ready.process_birth_id"),
    ("ready-boot-manifest", "ready.boot_manifest_hash"),
    ("ready-schema", "ready.schema_digest"),
    ("ready-endpoint", "ready.endpoint"),
    ("ready-source-closure", "ready.source_closure_digest"),
    ("current-source-inventory", "current.source_inventory_identity"),
])
def test_mismatched_ready_or_registration_evidence_is_named_and_refused(tmp_path, fault, key):
    current, ready, expected = _attach_inputs(tmp_path)
    if fault == "ready-not-ready":
        ready["status"] = "starting"
    elif fault == "ready-pid":
        ready["pid"] = 9999
    elif fault == "ready-birth":
        ready["process_birth_id"] = "windows-creation:9999"
    elif fault == "ready-boot-manifest":
        ready["boot_manifest_hash"] = "hash-other"
    elif fault == "ready-schema":
        ready["schema_digest"] = "schema-other"
    elif fault == "ready-endpoint":
        ready["endpoint"] = "http://127.0.0.1:50932"
    elif fault == "ready-source-closure":
        ready["source_closure_digest"] = "closure-other"
    elif fault == "current-source-inventory":
        current["source_inventory_identity"] = "other-inventory"

    mismatches = host_bootstrap._attach_static_mismatches(current, ready, expected, "")

    assert mismatches
    assert all(item["key"].startswith(("ready.", "current.")) for item in mismatches)
    assert key in [item["key"] for item in mismatches]


def test_stale_boot_manifest_is_refused_by_the_live_check(tmp_path, monkeypatch):
    current, ready, expected = _attach_inputs(tmp_path)
    monkeypatch.setattr(host_bootstrap, "_attach_static_mismatches", lambda *_args: [])
    from astrid.core.execution import generic_host

    monkeypatch.setattr(generic_host, "source_checkout_digest", lambda _path: "digest-1")
    monkeypatch.setattr(generic_host, "source_checkout_closure_digest", lambda _path: "closure-1")
    monkeypatch.setattr("astrid.core._shared.boot_manifest.load_boot_manifest_hash",
                        lambda *_args, **_kwargs: "hash-stale")

    rejections: list[str] = []
    receipt = host_bootstrap._attach_resident_host(
        current, ready, expected=expected, worker_path=Path(str(current["credential_file"])),
        runtime_epoch=1, runtime_instance_id="rt-1", inventory_identity="", rejections=rejections)

    assert receipt is None
    assert any("live.boot_manifest_hash" in reason for reason in rejections)


def test_legacy_unscoped_registration_is_diagnostic_only():
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="diagnostic only"):
        host_bootstrap._registered_host_status({"pid": 4321, "process_birth_id": "birth-legacy"})


def test_legacy_unscoped_registration_never_signals_a_group(monkeypatch):
    monkeypatch.setattr(host_bootstrap, "_stop_group",
                        lambda *_args, **_kwargs: pytest.fail("signalled a legacy pid"))
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="diagnostic only"):
        host_bootstrap._terminate_old_host({"pid": 4321, "process_birth_id": "birth-legacy"})


@pytest.mark.xfail(**XFAIL)
def test_replayed_attempt_evidence_is_refused(tmp_path):
    """A ready marker from another launch attempt must be named, not attached."""
    current, ready, _expected = _attach_inputs(tmp_path)
    ready["runtime_service_launch_id"] = "a" * 32

    mismatches = host_bootstrap._attach_static_mismatches(current, ready, dict(current), "")

    assert any(item["key"] == "ready.runtime_service_launch_id" for item in mismatches)
