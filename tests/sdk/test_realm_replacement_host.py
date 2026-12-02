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
        "host_runtime_epoch": 1, "runtime_instance_id": "original",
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
    def client(endpoint, token):
        assert endpoint == state["endpoint"] and token == "test-only"
        return SimpleNamespace(health=lambda: dict(health))
    monkeypatch.setattr(generic_host, "RuntimeProtocolClient", client)
    monkeypatch.setattr(host, "_registered_host_status", lambda _: "ours")
    monkeypatch.setattr(host, "_host_idle", lambda *_: True)
    calls = []
    def retire(record, root):
        # The real retirement is still responsible for checked signalling.
        assert record == state and root == support
        calls.append((record["runtime_instance_id"], record["pid"]))
    monkeypatch.setattr(host, "_retire_host_locked", retire)
    return SimpleNamespace(support=support, state=state, ready=ready, value=value,
                           health=health, write=write, calls=calls, worker=worker)


def test_old_owner_idle_host_retires_before_rotation(old_host):
    x = old_host
    host.retire_idle_pack_host_for_realm_replacement(x.value, x.support)
    assert x.calls == [("original", 42)]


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
