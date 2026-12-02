"""The old SDK host is retired under its exact owner, before realm replacement."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from astrid.core.execution import generic_host
from astrid.sdk import host_bootstrap as host

pytestmark = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux warm pod")


@pytest.fixture
def old_host(tmp_path, monkeypatch):
    support = tmp_path / "runtime"
    worker = support / "credentials" / "worker.token"
    worker.parent.mkdir(parents=True)
    worker.write_text("test-only")
    worker.chmod(0o600)
    state_path = support / "generic-host.json"
    ready_path = support / "generic-host.ready.json"
    state = {
        "pid": 42, "endpoint": "http://127.0.0.1:12345",
        "runtime_instance_id": "original", "runtime_epoch": 1,
        "executor_id": host.PACK_HOST_ACTOR, "support_root": str(support),
        "credential_file": str(worker), "ready_file": str(ready_path),
        "process_birth_id": "original-birth", "runtime_service_launch_id": None,
    }
    value = {
        "host_status": "ready", "host_pid": 42, "host_ready_file": str(ready_path),
        "host_executor_id": host.PACK_HOST_ACTOR, "host_runtime_instance_id": "original",
        "host_runtime_epoch": 1, "runtime_instance_id": "original", "realm_id": "realm",
        "endpoint": state["endpoint"], "worker_credential_file": str(worker),
        "worker_actor": host.PACK_HOST_ACTOR, "worker_scopes": host.PACK_HOST_SCOPES,
    }
    health = {"status": "ok", "runtime_instance_id": "original", "runtime_epoch": 1,
              "services": []}
    ready = dict(state, status="ready")
    def write():
        state_path.write_text(json.dumps(state))
        ready_path.write_text(json.dumps(ready))
    write()
    handshake = {"actor_id": host.PACK_HOST_ACTOR, "scopes": ["worker:execute"],
                 "realm_id": "realm", "schema_digest": "test-schema", "protocol": "workspace.v1"}
    faults = {}
    events = []
    authenticate = generic_host.RuntimeProtocolClient._authenticate_worker

    def client(endpoint, token):
        assert endpoint == state["endpoint"]
        def read_health():
            events.append("health")
            return dict(health)
        def authenticate_handshake(name, version, scopes):
            events.append("handshake")
            assert (name, version, scopes) == ("astrid-generic-host", "1", ["worker:execute"])
            if token != "test-only" or faults.get("revoked"):
                raise RuntimeError("worker authorization rejected")
            if faults.get("rotation"):
                health["runtime_instance_id"] = "new"
                health["runtime_epoch"] = 2
            return dict(handshake)
        result = SimpleNamespace(health=read_health, schema_digest="test-schema",
                                 generated=SimpleNamespace(handshake=authenticate_handshake))
        result._authenticate_worker = lambda actor: authenticate(result, actor)
        return result
    monkeypatch.setattr(generic_host, "RuntimeProtocolClient", client)
    monkeypatch.setattr(host, "_registered_host_status", lambda _: "ours")
    monkeypatch.setattr(host, "_host_idle", lambda *_: True)
    calls = []
    def retire(record, root):
        # The real retirement is still responsible for checked signalling.
        assert record == state and root == support
        calls.append((record["runtime_instance_id"], record["pid"]))
        events.append("retire")
    monkeypatch.setattr(host, "_retire_host_locked", retire)
    return SimpleNamespace(support=support, state=state, ready=ready, value=value,
                           health=health, write=write, calls=calls, worker=worker,
                           handshake=handshake, faults=faults, events=events)


def test_old_owner_idle_host_retires_before_rotation(old_host):
    x = old_host
    host.retire_idle_pack_host_for_realm_replacement(x.value, x.support)
    assert x.calls == [("original", 42)]
    assert x.events == ["health", "handshake", "health", "retire"]


@pytest.mark.parametrize("fault", ["new-owner", "new-epoch", "wrong-endpoint", "ready-birth",
                                   "registration-pid", "busy", "foreign", "reused",
                                   "wrong-receipt", "wrong-scopes", "unsafe-worker"])
def test_mismatched_or_unproved_host_never_retires(old_host, monkeypatch, fault):
    x = old_host
    if fault == "new-owner":
        x.health["runtime_instance_id"] = "new"
    elif fault == "new-epoch":
        x.health["runtime_epoch"] = 2
    elif fault == "wrong-endpoint":
        x.value["endpoint"] = "http://127.0.0.1:12346"
    elif fault == "ready-birth":
        x.ready["process_birth_id"] = "other"
    elif fault == "registration-pid":
        x.state["pid"] = 43
    elif fault == "busy":
        monkeypatch.setattr(host, "_host_idle", lambda *_: False)
    elif fault in {"foreign", "reused"}:
        monkeypatch.setattr(host, "_registered_host_status", lambda _: fault)
    elif fault == "wrong-receipt":
        x.value["host_runtime_instance_id"] = "other"
    elif fault == "wrong-scopes":
        x.value["worker_scopes"] = ()
    elif fault == "unsafe-worker":
        x.worker.chmod(0o644)
    x.write()
    with pytest.raises(host.PackHostBootstrapError):
        host.retire_idle_pack_host_for_realm_replacement(x.value, x.support)
    assert not x.calls
    assert (x.support / "generic-host.json").is_file()
    assert (x.support / "generic-host.ready.json").is_file()


@pytest.mark.parametrize("supervised", ["registration", "health"])
def test_supervised_host_stays_with_runtime(old_host, supervised):
    x = old_host
    if supervised == "registration":
        x.state["runtime_service_launch_id"] = "owned-by-runtime"
    else:
        x.health["services"] = [{"name": "pack-host", "state": "running"}]
    x.write()
    host.retire_idle_pack_host_for_realm_replacement(x.value, x.support)
    assert not x.calls


def test_direct_runtime_without_host_has_nothing_to_retire(tmp_path):
    host.retire_idle_pack_host_for_realm_replacement({}, tmp_path)


def test_no_host_receipt_never_drops_an_existing_marker(old_host):
    x = old_host
    with pytest.raises(host.PackHostBootstrapError):
        host.retire_idle_pack_host_for_realm_replacement({}, x.support)
    assert not x.calls
    assert (x.support / "generic-host.json").is_file()


@pytest.mark.parametrize("fault", ["wrong-token", "revoked", "actor", "scope", "realm",
                                   "schema", "protocol", "missing-realm", "rotation", "census"])
def test_authentication_refusal_blocks_replacement_and_ready_publication(old_host, tmp_path, monkeypatch, fault):
    from astrid.packs.runpod import pod_reset

    x = old_host
    if fault == "wrong-token":
        x.worker.write_text("wrong-valid-shaped-worker-token")
    elif fault == "revoked":
        x.faults["revoked"] = True
    elif fault == "actor":
        x.handshake["actor_id"] = "foreign"
    elif fault == "scope":
        x.handshake["scopes"] = ["projects:read"]
    elif fault == "realm":
        x.handshake["realm_id"] = "foreign"
    elif fault == "schema":
        x.handshake["schema_digest"] = "foreign"
    elif fault == "protocol":
        x.handshake["protocol"] = "workspace.v0"
    elif fault == "missing-realm":
        x.value["realm_id"] = ""
    elif fault == "rotation":
        x.faults["rotation"] = True
    elif fault == "census":
        def uncertain(_):
            raise host.PackHostBootstrapError("host absence unproved by incomplete census")
        monkeypatch.setattr(host, "_registered_host_status", uncertain)

    template = tmp_path / "template"
    template.mkdir()
    ready = tmp_path / "pod-ready.json"
    ready.write_text("old ready")
    prepared = tmp_path / "prepared.json"
    active = tmp_path / "active.json"
    active.write_text("{}")
    monkeypatch.setattr(pod_reset, "realm_root", lambda *_: tmp_path / "realm")
    monkeypatch.setattr(pod_reset, "_owner_token", lambda *_: "test-owner-token")
    monkeypatch.setattr(pod_reset, "replace_realm", lambda *_a, **_kw: pytest.fail("replacement authorized"))
    monkeypatch.setattr(pod_reset, "write_prepared", lambda *_a, **_kw: pytest.fail("ready published"))
    with pytest.raises(pod_reset.ResetError) as caught:
        pod_reset.reset(ensure=lambda: dict(x.value), data_root=x.support.parent,
                        template=template, lock=tmp_path / "reset.lock",
                        prepared=prepared, ready=ready, active=active)
    assert caught.value.reason == "template_restore"
    assert x.events[0] == "health"
    if fault != "missing-realm":
        assert "handshake" in x.events
    if fault in {"rotation", "census"}:
        assert x.events == ["health", "handshake", "health"]
    assert not x.calls
    assert (x.support / "generic-host.json").is_file()
    assert (x.support / "generic-host.ready.json").is_file()
    assert not ready.exists() and not prepared.exists() and active.exists()


def test_supervised_host_does_not_authenticate_for_sdk_retirement(old_host):
    x = old_host
    x.health["services"] = [{"name": "pack-host", "state": "running"}]
    x.faults["revoked"] = True
    host.retire_idle_pack_host_for_realm_replacement(x.value, x.support)
    assert x.events == ["health"] and not x.calls
