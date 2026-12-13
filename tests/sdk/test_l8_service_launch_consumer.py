"""38-L8: the Agent consumes the landed Linux service-launch packet.

The Runtime's packet is authority only when it names this live process, this
support root, this Runtime instance and one fresh attempt, and when the kernel
authenticated the sender.  Everything else is transport and is refused.
"""
from __future__ import annotations

import json
import os
import socket
import struct
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from astrid.core._shared.boot_manifest import load_boot_manifest_hash
from astrid.sdk import host_bootstrap
from tests.sdk.test_host_recovery import Harness

ATTEMPT = "a" * 32
INSTANCE = "b" * 32


def _real_clock():
    from runtime_protocol import process_binding

    return dict(process_binding.observation_clock())


def _leader_identity():
    return {"pid": os.getpid(), "uid": os.geteuid(), "parent_pid": os.getppid(),
            "birth_id": host_bootstrap._host_birth_identity(os.getpid()),
            "process_group": os.getpid(), "session_id": os.getpid()}


def _packet(root, **changes):
    packet = {
        "version": 1, "service_name": "pack-host", "support_root": str(root),
        "runtime_instance_id": INSTANCE, "runtime_service_launch_id": ATTEMPT,
        "pid": os.getpid(), "process_birth_id": host_bootstrap._host_birth_identity(os.getpid()),
        "clock": _real_clock(), "pgid": os.getpid(), "sid": os.getpid(),
    }
    packet.update(changes)
    return packet


def _canonical(packet):
    return json.dumps(packet, sort_keys=True, separators=(",", ":")).encode("ascii")


@pytest.fixture
def leader(monkeypatch):
    """This process observed as the private session leader the packet must name."""
    from runtime_protocol import process_binding

    identity = _leader_identity()
    monkeypatch.setattr(process_binding, "identity", lambda _pid: dict(identity))
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_NAME", "pack-host")
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_LAUNCH_ID", ATTEMPT)
    return identity


class _Channel:
    family = socket.AF_UNIX
    type = socket.SOCK_SEQPACKET

    def __init__(self, packet, *, peer=None, credentials=None, extra=b"", flags=0,
                 peer_unavailable=False):
        self.peer = peer or (os.getppid(), os.geteuid(), os.getegid())
        self.credentials = credentials if credentials is not None else self.peer
        self.reads = [(_canonical(packet), self.credentials, flags, None), (extra, [], 0, None)]
        self.peer_unavailable = peer_unavailable

    def setsockopt(self, *_args):
        return None

    def getsockopt(self, level, option, _length):
        assert (level, option) == (socket.SOL_SOCKET, socket.SO_PEERCRED)
        if self.peer_unavailable:
            raise OSError("peer credentials unavailable")
        return struct.pack("3i", *self.peer)

    def settimeout(self, _value):
        return None

    def recvmsg(self, _size, _ancillary):
        data, credentials, flags, address = self.reads.pop(0)
        return data, [(socket.SOL_SOCKET, socket.SCM_CREDENTIALS,
                       struct.pack("3i", *credentials))] if credentials else [], flags, address

    def close(self):
        return None


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    instance = Harness(tmp_path, monkeypatch)
    yield instance
    instance.cleanup()


def test_valid_packet_names_this_live_attempt(fresh, leader):
    receipt = host_bootstrap._validate_service_launch_packet(
        _packet(fresh.support), support_root=fresh.support, runtime_instance_id=INSTANCE)

    assert receipt["pid"] == os.getpid()
    assert receipt["process_birth_id"] == leader["birth_id"]
    assert receipt["runtime_service_launch_id"] == ATTEMPT
    assert receipt["runtime_instance_id"] == INSTANCE
    assert receipt["support_root"] == str(fresh.support)
    assert receipt["clock"] == _real_clock()


@pytest.mark.parametrize(("field", "value"), [
    ("version", True), ("version", 2), ("service_name", "chat"),
    ("runtime_instance_id", "c" * 32), ("runtime_service_launch_id", "short"),
    ("support_root", "/other/support"), ("pid", os.getpid() + 1),
    ("pgid", os.getpid() + 1), ("sid", os.getpid() + 1),
    ("process_birth_id", "proc-start-ticks:1;boot:other;pidns:1"),
    ("clock", None),
])
def test_packet_substitution_is_refused(fresh, leader, field, value):
    with pytest.raises(host_bootstrap.PackHostBootstrapError):
        host_bootstrap._validate_service_launch_packet(
            _packet(fresh.support, **{field: value}),
            support_root=fresh.support, runtime_instance_id=INSTANCE)


@pytest.mark.parametrize("damage", ["extra-key", "missing-key", "stale-clock"])
def test_malformed_or_stale_packet_is_refused(fresh, leader, damage):
    packet = _packet(fresh.support)
    if damage == "extra-key":
        packet["parent_pid"] = os.getppid()
    elif damage == "missing-key":
        del packet["sid"]
    else:
        packet["clock"] = {**packet["clock"], "boot_id": "00000000-0000-0000-0000-000000000000"}
    with pytest.raises(host_bootstrap.PackHostBootstrapError):
        host_bootstrap._validate_service_launch_packet(
            packet, support_root=fresh.support, runtime_instance_id=INSTANCE)


def test_packet_for_another_attempt_than_the_transport_is_refused(fresh, leader, monkeypatch):
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_LAUNCH_ID", "c" * 32)
    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="differs from its transport"):
        host_bootstrap._validate_service_launch_packet(
            _packet(fresh.support), support_root=fresh.support, runtime_instance_id=INSTANCE)


@pytest.mark.parametrize("damage", ["peer", "no-peer", "credentials", "extra-packet", "non-canonical"])
def test_channel_framing_is_authenticated_and_single_use(fresh, leader, damage):
    packet = _packet(fresh.support)
    options = {}
    if damage == "peer":
        options["peer"] = (os.getppid() + 1, os.geteuid(), os.getegid())
    elif damage == "no-peer":
        options["peer_unavailable"] = True
    elif damage == "credentials":
        options["credentials"] = (os.getppid() + 1, os.geteuid(), os.getegid())
    elif damage == "extra-packet":
        options["extra"] = _canonical(packet)
    channel = _Channel(packet, **options)
    if damage == "non-canonical":
        channel.reads[0] = (b" " + _canonical(packet), channel.credentials, 0, None)
    with pytest.raises(host_bootstrap.PackHostBootstrapError):
        host_bootstrap._read_service_launch_packet(
            channel, support_root=fresh.support, runtime_instance_id=INSTANCE)


def test_missing_or_malformed_channel_is_refused(monkeypatch):
    monkeypatch.setenv("ASTRID_RUNTIME_SERVICE_NAME", "pack-host")
    for raw in (None, "", "abc", "0", "2"):
        if raw is None:
            monkeypatch.delenv("ASTRID_RUNTIME_CUSTODY_SERVICE_LAUNCH_FD", raising=False)
        else:
            monkeypatch.setenv("ASTRID_RUNTIME_CUSTODY_SERVICE_LAUNCH_FD", raw)
        with pytest.raises(host_bootstrap.PackHostBootstrapError, match="missing or malformed"):
            host_bootstrap._consume_linux_service_launch(
                support_root=Path("."), runtime_instance_id=INSTANCE)


def test_fresh_registration_binds_the_receipt_to_the_attempt_and_manifest(fresh, leader, monkeypatch):
    """A valid packet registers this attempt and the boot manifest it was launched for."""
    monkeypatch.setenv("ASTRID_RUNTIME_CUSTODY_SERVICE_LAUNCH_FD", "9")
    monkeypatch.setattr(host_bootstrap, "_open_service_launch_channel",
                        lambda _descriptor: _Channel(_packet(fresh.support)))
    value = dict(fresh.value)
    value["runtime_instance_id"] = INSTANCE

    with pytest.raises(host_bootstrap._ForegroundHost):
        host_bootstrap.ensure_pack_host(value, reconfigure_action="restart Astrid", _foreground=True)

    state = fresh.marker()
    assert state["pid"] == os.getpid()
    assert state["process_birth_id"] == leader["birth_id"]
    assert state["runtime_service_launch_id"] == ATTEMPT
    assert state["runtime_instance_id"] == INSTANCE
    assert state["support_root"] == str(fresh.support)
    assert state["boot_manifest_hash"] == load_boot_manifest_hash(
        Path(state["boot_manifest_path"]), support_root=fresh.support)


def test_valid_receipt_cannot_replay_a_registered_attempt(fresh, leader, monkeypatch):
    """The same attempt is single-use even when its packet is authentic."""
    state_path = fresh.support / "generic-host.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps({
        "pid": 4321, "process_birth_id": "proc-start-ticks:1;boot:x;pidns:1",
        "support_root": str(fresh.support), "runtime_instance_id": INSTANCE,
        "runtime_service_launch_id": ATTEMPT,
    }), encoding="utf-8")
    monkeypatch.setenv("ASTRID_RUNTIME_CUSTODY_SERVICE_LAUNCH_FD", "9")
    monkeypatch.setattr(host_bootstrap, "_open_service_launch_channel",
                        lambda _descriptor: _Channel(_packet(fresh.support)))
    value = dict(fresh.value)
    value["runtime_instance_id"] = INSTANCE

    with pytest.raises(host_bootstrap.PackHostBootstrapError, match="already registered"):
        host_bootstrap.ensure_pack_host(value, reconfigure_action="restart Astrid", _foreground=True)

    assert json.loads(state_path.read_text(encoding="utf-8"))["runtime_service_launch_id"] == ATTEMPT


def test_the_landed_producer_packet_is_accepted_by_the_consumer(fresh, leader, monkeypatch):
    """The frozen producer's own deliver_launch payload validates here, byte for byte."""
    from runtime_protocol import platform, process_binding, services

    clock = _real_clock()
    pid = os.getpid()
    ticks = host_bootstrap._host_birth_identity(pid).split(";")[0].split(":", 1)[1]
    # The real producer runs in the child's parent, so its own pid is the
    # child's parent pid. This process plays both roles.
    runtime_os = SimpleNamespace(**{**vars(os), "getpid": os.getppid})
    monkeypatch.setattr(services, "os", runtime_os)
    leader_row = {"pid": pid, "parent_pid": os.getppid(), "process_group": pid, "session_id": pid}
    expected = {**leader_row, "birth_id": leader["birth_id"], "uid": os.geteuid()}
    sample = SimpleNamespace(status="complete", unknown={}, unverified_parents=(), exited={},
        live={pid: dict(expected)},
        topology_scope={"boot_id": clock["boot_id"], "pidns_inode": clock["pidns_inode"]},
        topology_clock=dict(clock), topology={pid: dict(leader_row, kind="live", start_ticks=ticks)})
    held = MagicMock()
    held.__enter__.return_value = held
    spec = services.parse_services({"version": 1, "services": [
        {"name": "pack-host", "argv": ["host"], "restart": "on-failure", "env": {}}]})
    config = services.ServiceConfiguration(spec, sys.executable, fresh.source)
    supervisor = services.ServiceSupervisor(config, support_root=fresh.support, realm_root=fresh.support,
        realm_id="realm", runtime_endpoint="http://localhost", log_directory=fresh.support, grace=0.01)
    item = supervisor._services[0]
    item.process = SimpleNamespace(pid=pid)
    item.launch_binding = (fresh.support, INSTANCE, ATTEMPT, item.process)
    monkeypatch.setattr(process_binding, "observation_clock", lambda: dict(clock))
    monkeypatch.setattr(process_binding, "identity", lambda _pid: dict(expected))
    monkeypatch.setattr(process_binding, "retain_child", lambda *_args, **_kwargs: held)
    monkeypatch.setattr(process_binding, "census",
                        lambda *, include_topology: sample if include_topology else None)
    monkeypatch.setattr(platform, "tree_exited", lambda _process: False)
    sent = []
    channel = SimpleNamespace(send=lambda payload: sent.append(payload) or len(payload))

    item.deliver_launch(channel, support=fresh.support, instance=INSTANCE,
                        attempt=ATTEMPT, reap_guard=threading.Lock())

    receipt = host_bootstrap._validate_service_launch_packet(
        json.loads(sent[0]), support_root=fresh.support, runtime_instance_id=INSTANCE)
    assert receipt["runtime_service_launch_id"] == ATTEMPT
    assert receipt["process_birth_id"] == leader["birth_id"]
    assert sent[0] == _canonical(json.loads(sent[0]))
