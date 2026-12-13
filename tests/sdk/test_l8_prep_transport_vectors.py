"""38-L8 prep: transport rejection vectors for Astrid's untrusted transport.

``astrid/services.py`` only declares services and hands a Runtime worker
handoff to the pack host.  It must never confer authority: omitted, substituted
or replayed transport material cannot make a host registered, retired or
supervised.  The Linux service-launch custody channel is consumed by the Agent
side, so every transport check runs here.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from astrid import services
from astrid.sdk import host_bootstrap
from tests.sdk.test_host_recovery import Harness

def _declaration(tmp_path, monkeypatch, **kwargs):
    monkeypatch.setattr(services.shutil, "which", lambda _name: "/usr/bin/bun")
    return services.service_declaration(
        source_checkout=kwargs.pop("source_checkout", tmp_path / "checkout"),
        data_root=kwargs.pop("data_root", tmp_path / "data"),
        python=kwargs.pop("python", "/usr/bin/python3"),
        **kwargs,
    )


def test_declaration_is_deterministic_and_shell_free(tmp_path, monkeypatch):
    first = _declaration(tmp_path, monkeypatch)
    second = _declaration(tmp_path, monkeypatch)
    assert first == second
    assert first["version"] == 1
    assert [service["name"] for service in first["services"]] == ["pack-host", "chat"]
    for service in first["services"]:
        assert isinstance(service["argv"], list) and service["argv"]
        assert Path(service["argv"][0]).is_absolute()
        assert not any("&&" in part or ";" in part for part in service["argv"])
        assert service["restart"] == "always"
    pack_host = first["services"][0]
    assert pack_host["argv"][1:4] == ["-X", "utf8", "-m"]
    assert pack_host["argv"][4] == "astrid.core.execution.generic_host"
    assert "--shell" not in pack_host["argv"]


def test_declaration_binds_only_explicit_service_environment(tmp_path, monkeypatch):
    for key in ("ASTRID_RUNTIME_SERVICE_NAME", "ASTRID_RUNTIME_SERVICE_LAUNCH_ID",
                "ASTRID_RUNTIME_CUSTODY_SERVICE_LAUNCH_FD", "PYTHONPATH", "PYTHONHOME"):
        monkeypatch.setenv(key, "injected")
    declaration = _declaration(tmp_path, monkeypatch)
    for service in declaration["services"]:
        for key in ("ASTRID_RUNTIME_SERVICE_NAME", "ASTRID_RUNTIME_SERVICE_LAUNCH_ID",
                    "ASTRID_RUNTIME_CUSTODY_SERVICE_LAUNCH_FD", "PYTHONPATH", "PYTHONHOME"):
            assert key not in service["env"], key
    # The transport may forward the pack-host interpreter, never a custody token.
    assert declaration["services"][0]["env"]["ASTRID_PACK_HOST_PYTHON"] == "/usr/bin/python3"


@pytest.mark.parametrize("field", ["source_checkout", "data_root", "chat_cwd"])
def test_declaration_refuses_relative_paths(tmp_path, monkeypatch, field):
    kwargs = {"source_checkout": tmp_path / "checkout", "data_root": tmp_path / "data"}
    kwargs[field] = Path("relative/path")
    with pytest.raises(ValueError, match="absolute"):
        _declaration(tmp_path, monkeypatch, **kwargs)


def test_declaration_refuses_a_missing_bun(tmp_path, monkeypatch):
    monkeypatch.setattr(services.shutil, "which", lambda _name: None)
    with pytest.raises(ValueError, match="Bun 1.3.14"):
        services.service_declaration(source_checkout=tmp_path, data_root=tmp_path)


def _shutdown_state(support: Path, **changes) -> dict:
    support.mkdir(parents=True, exist_ok=True)
    state = {"pid": 4321, "process_birth_id": "birth-1", "support_root": str(support),
             "source_checkout": str(support / "checkout"), "runtime_instance_id": "rt-1",
             "runtime_service_launch_id": "a" * 32, **changes}
    (support / "generic-host.json").write_text(json.dumps(state), encoding="utf-8")
    return state


@pytest.mark.parametrize("change", [
    {"runtime_instance_id": "rt-2"},
    {"runtime_instance_id": None},
    {"support_root": "/other/support"},
    {"source_checkout": "/other/checkout"},
])
def test_shutdown_refuses_a_registration_from_another_owner(tmp_path, change):
    _shutdown_state(tmp_path, **change)
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="differs from the selected Runtime owner"):
        services.prepare_pack_host_shutdown(
            support_root=tmp_path, source_checkout=tmp_path / "checkout",
            runtime_instance_id="rt-1",
        )


def test_shutdown_refuses_a_foreign_registered_process(tmp_path, monkeypatch):
    _shutdown_state(tmp_path)
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "foreign")
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="not this pack host"):
        services.prepare_pack_host_shutdown(
            support_root=tmp_path, source_checkout=tmp_path / "checkout",
            runtime_instance_id="rt-1",
        )


def test_shutdown_treats_an_unscoped_registration_as_diagnostic(tmp_path, monkeypatch):
    state = _shutdown_state(tmp_path)
    del state["runtime_service_launch_id"]
    (tmp_path / "generic-host.json").write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "gone")
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="scope is unverified"):
        services.prepare_pack_host_shutdown(
            support_root=tmp_path, source_checkout=tmp_path / "checkout",
            runtime_instance_id="rt-1",
        )


@pytest.fixture
def harness(tmp_path, monkeypatch):
    """A fresh support root with no registration, as a supervised launch starts."""
    instance = Harness(tmp_path, monkeypatch)
    yield instance
    instance.cleanup()


def _foreground_value(harness):
    value = dict(harness.value)
    value["runtime_instance_id"] = "instance-1"
    return value


def _foreground(harness, **kwargs):
    return host_bootstrap.ensure_pack_host(
        _foreground_value(harness), reconfigure_action="restart Astrid", _foreground=True, **kwargs)


def _state_path(tmp_path):
    return tmp_path / "support" / "generic-host.json"


# A complete Runtime Linux birth scope; bare or legacy tokens are diagnostic only.
SCOPED_BIRTH = "proc-start-ticks:1000;boot:12345678-1234-4234-8234-123456789abc;pidns:5"


def test_foreground_launch_omission_is_refused(harness, monkeypatch, tmp_path):
    """No Linux custody launch channel means no registration, not a best-effort host."""
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_NAME", "pack-host")
    monkeypatch.delenv("ASTRID_RUNTIME_CUSTODY_SERVICE_LAUNCH_FD", raising=False)
    monkeypatch.delenv("ASTRID_RUNTIME_SERVICE_LAUNCH_ID", raising=False)
    state_path = _state_path(tmp_path)
    state_path.unlink(missing_ok=True)
    with pytest.raises(host_bootstrap.PackHostBootstrapError):
        _foreground(harness)
    assert not state_path.exists()


def test_ambient_launch_id_is_not_a_launch_receipt(harness, monkeypatch, tmp_path):
    """A service-launch id in the environment is transport, never a custody receipt."""
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_NAME", "pack-host")
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_LAUNCH_ID", "d" * 32)
    monkeypatch.delenv("ASTRID_RUNTIME_CUSTODY_SERVICE_LAUNCH_FD", raising=False)
    state_path = _state_path(tmp_path)
    state_path.unlink(missing_ok=True)
    with pytest.raises(host_bootstrap.PackHostBootstrapError):
        _foreground(harness)
    assert not state_path.exists()


def test_launch_attempt_replay_is_refused(harness, monkeypatch, tmp_path):
    """An attempt id already registered for a live host cannot be replayed into a new launch.

    The packet is authentic and names this live attempt, so the refusal is the
    registered-attempt replay gate, not a missing transport descriptor.
    """
    from runtime_protocol import process_binding
    from tests.sdk.test_l8_service_launch_consumer import INSTANCE, _Channel, _packet

    state_path = _state_path(tmp_path)
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({
        "pid": 4321, "process_birth_id": SCOPED_BIRTH, "support_root": str(state_path.parent),
        "runtime_service_launch_id": "e" * 32, "runtime_instance_id": INSTANCE,
    }), encoding="utf-8")
    identity = {"pid": os.getpid(), "uid": os.geteuid(), "parent_pid": os.getppid(),
                "birth_id": host_bootstrap._host_birth_identity(os.getpid()),
                "process_group": os.getpid(), "session_id": os.getpid()}
    monkeypatch.setattr(process_binding, "identity", lambda _pid: dict(identity))
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_NAME", "pack-host")
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_LAUNCH_ID", "e" * 32)
    monkeypatch.setenv("ASTRID_RUNTIME_CUSTODY_SERVICE_LAUNCH_FD", "9")
    monkeypatch.setattr(host_bootstrap, "_open_service_launch_channel", lambda _descriptor: _Channel(
        _packet(harness.support, runtime_instance_id=INSTANCE,
                runtime_service_launch_id="e" * 32)))
    monkeypatch.setattr(host_bootstrap, "_registered_host_status", lambda _state: "ours")
    monkeypatch.setattr(host_bootstrap, "_host_idle", lambda *_args: True)
    monkeypatch.setattr(host_bootstrap, "_stop_group", lambda *_args, **_kwargs: False)
    value = _foreground_value(harness)
    value["runtime_instance_id"] = INSTANCE
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="already registered"):
        host_bootstrap.ensure_pack_host(value, reconfigure_action="restart Astrid", _foreground=True)
    assert json.loads(state_path.read_text(encoding="utf-8"))["runtime_service_launch_id"] == "e" * 32
